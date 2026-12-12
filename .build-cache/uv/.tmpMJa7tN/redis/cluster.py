import logging
import math
import random
import socket
import sys
import threading
import time
import weakref
from abc import ABC, abstractmethod
from collections import OrderedDict, defaultdict
from concurrent.futures import Future, ThreadPoolExecutor
from contextlib import contextmanager, nullcontext
from copy import copy
from enum import Enum
from functools import cache, partial
from itertools import chain
from types import MethodType
from typing import (
    TYPE_CHECKING,
    Any,
    Callable,
    Dict,
    Iterable,
    List,
    Literal,
    Optional,
    Set,
    Tuple,
    Type,
    Union,
)

if TYPE_CHECKING:
    from redis.keyspace_notifications import ClusterKeyspaceNotifications

from redis import _himport_exec
from redis._defaults import DEFAULT_RETRY_BASE, DEFAULT_RETRY_CAP, DEFAULT_RETRY_COUNT
from redis._parsers import CommandsParser, Encoder
from redis._parsers.helpers import parse_scan
from redis.backoff import ExponentialWithJitterBackoff, NoBackoff
from redis.cache import CacheConfig, CacheFactory, CacheFactoryInterface, CacheInterface
from redis.client import EMPTY_RESPONSE, CaseInsensitiveDict, PubSub, Redis
from redis.commands import RedisClusterCommands
from redis.commands.helpers import list_or_args, parse_pubsub_subscriptions
from redis.commands.metadata import (
    _DEFAULT_KEYED_METADATA,
    _DEFAULT_KEYLESS_METADATA,
    _METADATA_BY_REQUEST_POLICY,
    CommandMetadata,
    CommandPolicies,
    MetadataResolver,
    RequestPolicy,
    ResponsePolicy,
    StaticMetadataResolver,
)
from redis.commands.policies import PolicyResolver, StaticPolicyResolver
from redis.connection import (
    Connection,
    ConnectionPool,
    SSLConnection,
    parse_url,
)
from redis.crc import REDIS_CLUSTER_HASH_SLOTS, key_slot
from redis.event import (
    AfterPooledConnectionsInstantiationEvent,
    AfterPubSubConnectionInstantiationEvent,
    AfterSlotsCacheRefreshEvent,
    ClientType,
    EventDispatcher,
    EventListenerInterface,
)
from redis.exceptions import (
    AskError,
    AuthenticationError,
    AuthorizationError,
    ClusterDownError,
    ClusterError,
    ConnectionError,
    CrossSlotTransactionError,
    DataError,
    ExecAbortError,
    InvalidPipelineStack,
    MaxClientsReachedError,
    MaxConnectionsError,
    MovedError,
    RedisClusterException,
    RedisClusterUnreachableError,
    RedisError,
    ResponseError,
    SlotNotCoveredError,
    TimeoutError,
    TryAgainError,
    WatchError,
)
from redis.himport import HImportRegistry, parse_himport_set_args
from redis.lock import Lock
from redis.maint_notifications import (
    MaintNotificationsConfig,
    OSSMaintNotificationsHandler,
)
from redis.observability.recorder import (
    record_error_count,
    record_operation_duration,
)
from redis.retry import AbstractRetry, Retry
from redis.typing import (
    ChannelT,
    FieldT,
    PubSubHandler,
    Subscription,
)
from redis.utils import (
    check_protocol_version,
    command_text,
    deprecated_args,
    deprecated_function,
    dict_merge,
    experimental_method,
    list_keys_to_dict,
    merge_result,
    safe_str,
    str_if_bytes,
    truncate_text,
)

logger = logging.getLogger(__name__)


def is_debug_log_enabled():
    return logger.isEnabledFor(logging.DEBUG)


def get_node_name(host: str, port: Union[str, int]) -> str:
    return f"{host}:{port}"


@cache
def _resolve_localhost() -> str:
    """
    The address a node given as ``localhost`` is cached under. Resolved once,
    so lookups such as the one on every MOVED or ASK redirect don't each pay
    for a resolver call.
    """
    return socket.gethostbyname("localhost")


def _fill_missing_redirect_host(error: AskError, origin_host: str) -> None:
    """
    Give a MOVED or ASK redirect that came without a host the host of the node
    that sent it. A node whose endpoint is unknown
    (``cluster-preferred-endpoint-type unknown-endpoint``) redirects with only a
    port, as in ``MOVED 3999 :6381``, and expects the client to reach out on
    the endpoint it sent the command to.

    ``origin_host`` is the host the client connected to, which has already been
    through ``address_remap``, so the redirect is remapped a second time when it
    is followed. That is harmless for a remap that only picks the port, as for a
    proxy, but not for one that changes the host.
    """
    if not error.host:
        error.host = origin_host
        error.node_addr = error.host, error.port


@deprecated_args(
    allowed_args=["redis_node"],
    reason="Use get_connection(redis_node) instead",
    version="5.3.0",
)
def get_connection(redis_node: Redis, *args, **options) -> Connection:
    return redis_node.connection or redis_node.connection_pool.get_connection()


def parse_scan_result(command, res, **options):
    cursors = {}
    ret = []
    for node_name, response in res.items():
        cursor, r = parse_scan(response, **options)
        cursors[node_name] = cursor
        ret += r

    return cursors, ret


def parse_pubsub_numsub(command, res, **options):
    numsub_d = OrderedDict()
    for numsub_tups in res.values():
        for channel, numsubbed in numsub_tups:
            try:
                numsub_d[channel] += numsubbed
            except KeyError:
                numsub_d[channel] = numsubbed

    ret_numsub = [(channel, numsub) for channel, numsub in numsub_d.items()]
    return ret_numsub


def _first_successful_reply(res: Dict[str, Any]) -> Any:
    """
    Any reply will do: the errors were already raised or dropped, so every reply left is
    an equal success.
    """
    return next(iter(res.values()))


def _aggregate_replies(res: Dict[str, Any], aggregate: Callable[[Any], Any]) -> Any:
    """
    Fold the replies of several nodes into one, the way an ``agg_*`` response policy asks.

    An array reply is folded element-wise - SCRIPT EXISTS answers one flag per SHA1, WAITAOF
    a pair of counts - and any other reply is folded as a whole.
    """
    replies = list(res.values())
    if isinstance(replies[0], (list, tuple)):
        return [aggregate(column) for column in zip(*replies)]
    return aggregate(replies)


def _logical_and(values: Any) -> Any:
    # Keeps the type the replies were parsed into: integer flags stay integers, and the
    # booleans a response callback produced stay booleans.
    return type(values[0])(all(values))


def _logical_or(values: Any) -> Any:
    return type(values[0])(any(values))


# How the nodes a command is sent to are picked, by the command's request policy. Each
# callback is handed the cluster client, the name the command is routed by and the command's
# arguments, ``args[0]`` included. A MULTI_SHARD command routed here was not split - its keys
# share a slot, or are not at fixed positions - so it is routed by its keys as a whole.
_REQUEST_POLICY_CALLBACKS: Dict[RequestPolicy, Callable[..., List["ClusterNode"]]] = {
    RequestPolicy.DEFAULT_KEYLESS: lambda cluster, command, *args: [
        cluster.get_keyless_target_node(args[0])
    ],
    RequestPolicy.DEFAULT_KEYED: lambda cluster, command, *args: (
        cluster.get_nodes_from_slot(command, *args)
    ),
    RequestPolicy.DEFAULT_NODE: lambda cluster, command, *args: [
        cluster.get_default_node()
    ],
    RequestPolicy.ALL_SHARDS: lambda cluster, command, *args: cluster.get_primaries(),
    RequestPolicy.ALL_NODES: lambda cluster, command, *args: cluster.get_nodes(),
    RequestPolicy.ALL_REPLICAS: lambda cluster, command, *args: cluster.get_replicas(),
    RequestPolicy.MULTI_SHARD: lambda cluster, command, *args: (
        cluster.get_nodes_from_slot(command, *args)
    ),
    RequestPolicy.SPECIAL: lambda cluster, command, *args: cluster.get_special_nodes(),
}


# How the replies of a command sent to several nodes are folded into the one reply the caller
# gets, by the command's response policy. Each callback is handed the replies keyed by node
# name, and only once the command has no result callback of its own to merge them with - see
# ``RedisCluster._process_result``. The keyless and keyed defaults, and SPECIAL, leave the
# replies as they are: a SPECIAL command needs a result callback that knows its reply.
_RESPONSE_POLICY_CALLBACKS: Dict[ResponsePolicy, Callable[[Dict[str, Any]], Any]] = {
    ResponsePolicy.ONE_SUCCEEDED: _first_successful_reply,
    ResponsePolicy.ALL_SUCCEEDED: _first_successful_reply,
    ResponsePolicy.AGG_LOGICAL_AND: partial(_aggregate_replies, aggregate=_logical_and),
    ResponsePolicy.AGG_LOGICAL_OR: partial(_aggregate_replies, aggregate=_logical_or),
    ResponsePolicy.AGG_MIN: partial(_aggregate_replies, aggregate=min),
    ResponsePolicy.AGG_MAX: partial(_aggregate_replies, aggregate=max),
    ResponsePolicy.AGG_SUM: partial(_aggregate_replies, aggregate=sum),
    ResponsePolicy.SPECIAL: lambda res: res,
    ResponsePolicy.DEFAULT_KEYLESS: lambda res: res,
    ResponsePolicy.DEFAULT_KEYED: lambda res: res,
}


def _is_expected_node_error(error: BaseException) -> bool:
    """
    Whether the error is the answer a ``ONE_SUCCEEDED`` command expects from the shards
    that do not succeed: SCRIPT KILL is answered NOTBUSY by each shard that runs no script.
    An error that leaves the command in doubt - a connection error, CLUSTERDOWN, a
    redirection - is not.
    """
    return isinstance(error, ResponseError) and not isinstance(
        error, (ClusterDownError, AskError, TryAgainError)
    )


def _is_idle_node_error(error: BaseException) -> bool:
    """
    Whether the error only says the node had nothing to do: NOTBUSY, the answer of a shard
    that runs no script or function, which SCRIPT KILL and FUNCTION KILL get from all of
    them but the one running it.
    """
    return str(error).startswith("NOTBUSY")


def _one_succeeded_error_rank(error: BaseException) -> int:
    """
    How well an error explains why no node of a ``ONE_SUCCEEDED`` command succeeded, lowest
    first. An error that leaves the command in doubt comes first, as it keeps the command
    eligible for the retry it would otherwise get. An error from the node that runs the
    script - UNKILLABLE, as the script already wrote - comes next, as it says why the command
    failed. NOTBUSY comes last: it says only that the node had nothing to stop.
    """
    if not _is_expected_node_error(error):
        return 0
    return 2 if _is_idle_node_error(error) else 1


def _split_successes_and_failure(
    res: Dict[str, Any], response_policy: ResponsePolicy
) -> Tuple[Dict[str, Any], Optional[BaseException]]:
    """
    Separate the replies of a command sent to several nodes from the errors some answered with.

    Returns the replies to process and the error that fails the command instead, if any. Any
    error fails it, except under ``ONE_SUCCEEDED``, which fails only when no node succeeded,
    as the server's ``one_succeeded`` tip asks: there the Redis errors of the other nodes are
    dropped, even one that leaves its node in doubt, and when nothing else is left the error
    that best explains the failure is reported - see ``_one_succeeded_error_rank``. An error
    that is not a Redis error is a client fault, and fails the command either way.
    """
    replies = {}
    reported_error = None
    one_succeeded = response_policy is ResponsePolicy.ONE_SUCCEEDED
    for node_name, reply in res.items():
        if not isinstance(reply, BaseException):
            replies[node_name] = reply
        elif not one_succeeded or not isinstance(reply, RedisError):
            return replies, reply
        elif reported_error is None or _one_succeeded_error_rank(
            reply
        ) < _one_succeeded_error_rank(reported_error):
            reported_error = reply

    return replies, None if replies else reported_error


def _random_reply(res: Dict[str, Any]) -> Any:
    """
    RANDOMKEY: a key from any shard that has one, so the reply is None only when every
    shard is empty - which a single shard's reply cannot tell.
    """
    keys = [key for key in res.values() if key is not None]
    return random.choice(keys) if keys else None


# How the replies of a ``response_policy:special`` command are merged, by the routed command
# name. A SPECIAL command without an entry here keeps its replies keyed by node. INFO and the
# diagnostics commands - FUNCTION STATS, MEMORY DOCTOR, the LATENCY reports - rely on that:
# each node describes itself, and a section such as ``replication`` or ``server`` is about one
# process, so no field merges meaningfully across nodes.
_SPECIAL_RESPONSE_CALLBACKS: Dict[str, Callable[[Dict[str, Any]], Any]] = {
    "RANDOMKEY": _random_reply,
}


# One command of a ``MULTI_SHARD`` command split by hash slot: the slot, the arguments of the
# command that carries that slot's keys, the ordinals of those keys among the keys of the whole
# command, and the keys themselves.
_MultiShardSplit = Tuple[int, Tuple[Any, ...], List[int], List[Any]]


def _split_by_slot(
    args: Tuple[Any, ...],
    command_details: Optional[Dict[str, Any]],
    keyslot: Callable[[Any], int],
) -> Optional[List[_MultiShardSplit]]:
    """
    Split a ``MULTI_SHARD`` command into one command per hash slot its keys map to.

    The keys are located by the command's fixed key positions - ``first_key_pos``,
    ``last_key_pos`` and ``step_count`` of its ``COMMAND`` entry - so a key travels with the
    arguments of its step (MSET's value), and the arguments before the first key and after
    the last are repeated in every command. Each command keeps its keys in the order the
    caller gave them, and the commands are ordered by the slot's first key.

    When every key maps to one slot, the one command returned is the command as the caller
    sent it, and the caller routes it by that slot, so its keys are not hashed again.

    Returns None when the keys cannot be located that way - a ``movablekeys`` command, whose
    ``first_key_pos`` is 0, or a command the parser does not know - which leaves the command
    to be routed by its keys as a whole. Returns None for a single key too, which has nothing
    to split, before its slot is computed.
    """
    if not command_details:
        return None

    first = command_details["first_key_pos"]
    last = command_details["last_key_pos"]
    step = command_details["step_count"]
    if first <= 0 or step <= 0:
        return None

    last_index = last if last >= 0 else len(args) + last
    positions = range(first, last_index + 1, step)
    if len(positions) < 2 or positions[-1] + step > len(args):
        return None

    slots = [keyslot(args[position]) for position in positions]
    if slots.count(slots[0]) == len(slots):
        return [
            (
                slots[0],
                args,
                list(range(len(positions))),
                [args[position] for position in positions],
            )
        ]

    prefix = args[:first]
    suffix = args[positions[-1] + step :]
    by_slot: Dict[int, Tuple[List[Any], List[int], List[Any]]] = {}
    for ordinal, (position, slot) in enumerate(zip(positions, slots)):
        key = args[position]
        slot_args, ordinals, keys = by_slot.setdefault(slot, ([], [], []))
        slot_args.extend(args[position : position + step])
        ordinals.append(ordinal)
        keys.append(key)

    return [
        (slot, (*prefix, *slot_args, *suffix), ordinals, keys)
        for slot, (slot_args, ordinals, keys) in by_slot.items()
    ]


def _merge_multi_shard_replies(
    res: Dict[int, Any],
    splits: List[_MultiShardSplit],
    response_policy: ResponsePolicy,
) -> Any:
    """
    Merge the per-slot replies of a ``MULTI_SHARD`` command into the reply of the command
    the caller sent.

    A command with an aggregating response policy is folded by it - EXISTS and TOUCH sum
    their counts, MSET answers with one of its successes. Without one, the command answers
    with one value per key, as MGET does, and the values are put back in the caller's key
    order.
    """
    if response_policy not in (
        ResponsePolicy.DEFAULT_KEYED,
        ResponsePolicy.DEFAULT_KEYLESS,
    ):
        return _RESPONSE_POLICY_CALLBACKS[response_policy](res)

    merged: List[Any] = [None] * sum(len(ordinals) for _, _, ordinals, _ in splits)
    for slot, _, ordinals, _ in splits:
        for ordinal, value in zip(ordinals, res[slot]):
            merged[ordinal] = value
    return merged


def _record_replies(
    kept: Dict[Any, Any], replies: Iterable[Tuple[Any, Any]]
) -> Optional[BaseException]:
    """
    Record the replies that succeeded - keyed by slot for a split ``MULTI_SHARD`` command,
    by node name for a command sent to several nodes - and return the first error another
    one answered with, if any.

    A success is kept even when another slot or node fails, so a retry sends the command
    only where it has not been answered: sending it again would run a write twice and
    change what a summed reply counts.
    """
    error = None
    for key, reply in replies:
        if not isinstance(reply, BaseException):
            kept[key] = reply
        elif error is None:
            error = reply
    return error


def _keep_target_replies(
    replies: Dict[str, Any], target_nodes: Iterable["ClusterNode"]
) -> None:
    """
    Drop the kept replies of the nodes that are no longer among the targets of a command
    sent to several nodes, so a retry merges the replies of the current targets only - as
    the main path does. A node the topology refresh replaced has answered for a shard its
    replacement is asked about again.
    """
    names = {node.name for node in target_nodes}
    for name in [name for name in replies if name not in names]:
        del replies[name]


def _with_keys(options: Dict[str, Any], keys: List[Any]) -> Dict[str, Any]:
    """
    The options of one command of a split, which must carry that command's keys: the
    client-side cache stores a reply under the ``keys`` option it was sent with.
    """
    if "keys" not in options:
        return options
    return {**options, "keys": keys}


def parse_cluster_slots(
    resp: Any, **options: Any
) -> Dict[Tuple[int, int], Dict[str, Any]]:
    current_host = options.get("current_host", "")

    def fix_server(*args: Any) -> Tuple[str, Any]:
        return str_if_bytes(args[0]) or current_host, args[1]

    slots = {}
    for slot in resp:
        start, end, primary = slot[:3]
        replicas = slot[3:]
        slots[start, end] = {
            "primary": fix_server(*primary),
            "replicas": [fix_server(*replica) for replica in replicas],
        }

    return slots


def _pair_cluster_slots(slots):
    """Pair a CLUSTER SHARDS flat ``[start, end, start, end, ...]`` slot array
    into ``[(start, end), ...]``.

    CLUSTER SHARDS returns each shard's slots as a flat integer array in both
    RESP2 and RESP3; only the outer shard container differs between protocols.
    """
    return [(slots[i], slots[i + 1]) for i in range(0, len(slots), 2)]


def parse_cluster_shards(resp, **options):
    """
    Parse CLUSTER SHARDS response.
    """
    if not resp:
        return resp
    if isinstance(resp[0], dict):
        return resp
    shards = []
    for x in resp:
        shard = {"slots": [], "nodes": []}
        for i in range(0, len(x[1]), 2):
            shard["slots"].append((x[1][i], (x[1][i + 1])))
        nodes = x[3]
        for node in nodes:
            dict_node = {}
            for i in range(0, len(node), 2):
                dict_node[node[i]] = node[i + 1]
            shard["nodes"].append(dict_node)
        shards.append(shard)

    return shards


def parse_cluster_shards_with_str_keys(resp, **options):
    """
    Parse CLUSTER SHARDS with string top-level structural keys.

    RESP2 parsing exposes top-level shard keys as ``"slots"``/``"nodes"``
    while node attribute keys keep the connection's decoded/raw form. RESP3 can
    return top-level shard dictionaries directly, so normalize only the
    structural shard keys and preserve nested node dictionaries as delivered.
    """
    if not resp:
        return resp
    if not isinstance(resp[0], dict):
        return parse_cluster_shards(resp, **options)

    shards = []
    for shard_resp in resp:
        slots = shard_resp.get(b"slots", shard_resp.get("slots", []))
        nodes = shard_resp.get(b"nodes", shard_resp.get("nodes", []))
        shard = {
            "slots": _pair_cluster_slots(slots),
            "nodes": [dict(node) if isinstance(node, dict) else node for node in nodes],
        }
        shards.append(shard)
    return shards


def parse_cluster_shards_unified(resp, **options):
    """
    Parse CLUSTER SHARDS into the approved unified shape.

    Top-level shard keys and nested node attribute keys are strings for both
    RESP2 and RESP3 wire responses.
    """
    if not resp:
        return resp
    if isinstance(resp[0], dict):
        shards = []
        for shard_resp in resp:
            slots = shard_resp.get(b"slots", shard_resp.get("slots", []))
            nodes = shard_resp.get(b"nodes", shard_resp.get("nodes", []))
            shard = {
                "slots": _pair_cluster_slots(slots),
                "nodes": [
                    {str_if_bytes(k): v for k, v in node.items()}
                    if isinstance(node, dict)
                    else node
                    for node in nodes
                ],
            }
            shards.append(shard)
        return shards

    shards = []
    for x in resp:
        shard = {"slots": [], "nodes": []}
        for i in range(0, len(x[1]), 2):
            shard["slots"].append((x[1][i], x[1][i + 1]))
        nodes = x[3]
        for node in nodes:
            dict_node = {}
            for i in range(0, len(node), 2):
                dict_node[str_if_bytes(node[i])] = node[i + 1]
            shard["nodes"].append(dict_node)
        shards.append(shard)
    return shards


def parse_cluster_myshardid(resp, **options):
    """
    Parse CLUSTER MYSHARDID response.
    """
    return str_if_bytes(resp)


PRIMARY = "primary"
REPLICA = "replica"
SLOT_ID = "slot-id"

REDIS_ALLOWED_KEYS = (
    "connection_class",
    "connection_pool",
    "connection_pool_class",
    "client_name",
    "credential_provider",
    "db",
    "decode_responses",
    "encoding",
    "encoding_errors",
    "host",
    "driver_info",
    "lib_name",
    "lib_version",
    "max_connections",
    "nodes_flag",
    "redis_connect_func",
    "password",
    "port",
    "timeout",
    "queue_class",
    "retry",
    "retry_on_timeout",
    "protocol",
    "legacy_responses",
    "socket_connect_timeout",
    "socket_keepalive",
    "socket_keepalive_options",
    "socket_read_size",
    "socket_timeout",
    "ssl",
    "ssl_ca_certs",
    "ssl_ca_data",
    "ssl_ca_path",
    "ssl_certfile",
    "ssl_cert_reqs",
    "ssl_include_verify_flags",
    "ssl_exclude_verify_flags",
    "ssl_keyfile",
    "ssl_password",
    "ssl_check_hostname",
    "ssl_validate_ocsp",
    "ssl_validate_ocsp_stapled",
    "ssl_ocsp_context",
    "ssl_ocsp_expected_cert",
    "ssl_min_version",
    "ssl_ciphers",
    "unix_socket_path",
    "username",
    "cache",
    "cache_config",
    "maint_notifications_config",
)
KWARGS_DISABLED_KEYS = ("host", "port", "retry")


def cleanup_kwargs(**kwargs):
    """
    Remove unsupported or disabled keys from kwargs
    """
    connection_kwargs = {
        k: v
        for k, v in kwargs.items()
        if k in REDIS_ALLOWED_KEYS and k not in KWARGS_DISABLED_KEYS
    }

    return connection_kwargs


class MaintNotificationsAbstractRedisCluster:
    """
    Abstract class for handling maintenance notifications logic.
    This class is expected to be used as base class together with RedisCluster.

    This class is intended to be used with multiple inheritance!

    All logic related to maintenance notifications is encapsulated in this class.
    """

    def __init__(
        self,
        maint_notifications_config: Optional[MaintNotificationsConfig],
        **kwargs,
    ):
        # Initialize maintenance notifications.
        # The RESP3 requirement is validated in RedisCluster.__init__ before the
        # NodesManager is constructed; this mixin is only ever run from there, so
        # the config it receives has already been validated.
        is_protocol_supported = check_protocol_version(kwargs.get("protocol"), 3)

        if maint_notifications_config is None and is_protocol_supported:
            maint_notifications_config = MaintNotificationsConfig()

        self.maint_notifications_config = maint_notifications_config

        if self.maint_notifications_config and self.maint_notifications_config.enabled:
            self._oss_cluster_maint_notifications_handler = (
                OSSMaintNotificationsHandler(self, self.maint_notifications_config)
            )
            # Update connection kwargs for all future nodes connections
            self._update_connection_kwargs_for_maint_notifications(
                self._oss_cluster_maint_notifications_handler
            )
            # Update existing nodes connections - they are created as part of the RedisCluster constructor
            for node in self.get_nodes():
                if node.redis_connection is None:
                    continue
                node.redis_connection.connection_pool.update_maint_notifications_config(
                    self.maint_notifications_config,
                    oss_cluster_maint_notifications_handler=self._oss_cluster_maint_notifications_handler,
                )
        else:
            self._oss_cluster_maint_notifications_handler = None

    def _update_connection_kwargs_for_maint_notifications(
        self, oss_cluster_maint_notifications_handler: OSSMaintNotificationsHandler
    ):
        """
        Update the connection kwargs for all future connections.
        """
        self.nodes_manager.connection_kwargs.update(
            {
                "oss_cluster_maint_notifications_handler": oss_cluster_maint_notifications_handler,
            }
        )


# Topology refreshes triggered by errors (connection errors, the MOVED
# threshold, pipeline failures, pubsub repair) run at most once per this many
# seconds per client. Requests in between are collapsed into one refresh, run by
# the next command once the interval has passed. After refreshes that failed in
# a row, the next one waits as long as the client's retry backoff says for that
# many failures, but never less than this. Server-pushed refreshes (SMIGRATED),
# the first initialize and direct ``NodesManager.initialize()`` calls, such as
# the one a CLUSTERDOWN or an uncovered slot runs, are not limited. This is the
# default of the cluster clients' ``topology_refresh_min_interval`` argument.
_TOPOLOGY_REFRESH_MIN_INTERVAL_SECONDS = 1.0


def _topology_refresh_delay(
    retry: AbstractRetry | None,
    failed_refreshes: int,
    min_interval: float | None = None,
) -> float:
    """
    How long an error-triggered topology refresh waits after the previous one:
    the minimum interval, or what the retry backoff gives for that many failed
    refreshes in a row, whichever is longer. A :min_interval: of None stands for
    _TOPOLOGY_REFRESH_MIN_INTERVAL_SECONDS.
    """
    if min_interval is None:
        min_interval = _TOPOLOGY_REFRESH_MIN_INTERVAL_SECONDS
    delay = min_interval
    # A duck-typed retry policy may have no backoff to compute a delay from
    backoff = getattr(retry, "_backoff", None)
    if failed_refreshes and backoff is not None:
        delay = max(delay, backoff.compute(failed_refreshes))
    return delay


def _should_request_refresh(reinitialize_steps: int, reinitialize_counter: int) -> bool:
    """
    Whether the error just counted reached the ``reinitialize_steps`` threshold,
    so a topology refresh should be asked for. With ``reinitialize_steps`` 1 a
    refresh is asked for on every MOVED error, with 0 never on MOVED errors. A
    negative value works like its absolute value.
    """
    return bool(reinitialize_steps) and reinitialize_counter % reinitialize_steps == 0


def _error_to_raise(
    last_refresh_unreachable_args: Optional[Tuple[Any, ...]],
    error: Exception,
) -> Exception:
    """
    The error a command, pipeline or transaction that gave up on :error:
    raises. While the last topology refresh reached no node (it raised a
    :class:`~.RedisClusterUnreachableError` with
    :last_refresh_unreachable_args:), a connection or timeout error is raised
    as a new :class:`~.RedisClusterUnreachableError` with those args and
    :error: as its cause, so a cluster that cannot be reached fails as a
    :class:`~.RedisClusterException`, whichever command ran the refresh.
    """
    if not isinstance(last_refresh_unreachable_args, tuple) or (
        type(error) not in (ConnectionError, TimeoutError)
    ):
        return error
    outage_error = RedisClusterUnreachableError(*last_refresh_unreachable_args)
    outage_error.__cause__ = error
    outage_error.__suppress_context__ = True
    return outage_error


class AbstractRedisCluster:
    RedisClusterRequestTTL = 16

    PRIMARIES = "primaries"
    REPLICAS = "replicas"
    ALL_NODES = "all"
    RANDOM = "random"
    DEFAULT_NODE = "default-node"

    NODE_FLAGS = {PRIMARIES, REPLICAS, ALL_NODES, RANDOM, DEFAULT_NODE}

    COMMAND_FLAGS = dict_merge(
        list_keys_to_dict(
            [
                "ACL CAT",
                "ACL DELUSER",
                "ACL DRYRUN",
                "ACL GENPASS",
                "ACL GETUSER",
                "ACL HELP",
                "ACL LIST",
                "ACL LOG",
                "ACL LOAD",
                "ACL SAVE",
                "ACL SETUSER",
                "ACL USERS",
                "ACL WHOAMI",
                "AUTH",
                "BACKUP ABORT",
                "BACKUP CLEANUP",
                "BACKUP LIST",
                "BACKUP SEAL",
                "BACKUP START",
                "BACKUP STATUS",
                "CLIENT LIST",
                "CLIENT SETINFO",
                "CLIENT SETNAME",
                "CLIENT GETNAME",
                "CONFIG SET",
                "CONFIG REWRITE",
                "CONFIG RESETSTAT",
                "TIME",
                "PUBSUB CHANNELS",
                "PUBSUB NUMPAT",
                "PUBSUB NUMSUB",
                "PUBSUB SHARDCHANNELS",
                "PUBSUB SHARDNUMSUB",
                "PING",
                "INFO",
                "SHUTDOWN",
                "KEYS",
                "DBSIZE",
                "BGSAVE",
                "SLOWLOG GET",
                "SLOWLOG LEN",
                "SLOWLOG RESET",
                "WAIT",
                "WAITAOF",
                "SAVE",
                "MEMORY PURGE",
                "MEMORY MALLOC-STATS",
                "MEMORY STATS",
                "LASTSAVE",
                "CLIENT TRACKINGINFO",
                "CLIENT PAUSE",
                "CLIENT UNPAUSE",
                "CLIENT UNBLOCK",
                "CLIENT ID",
                "CLIENT REPLY",
                "CLIENT GETREDIR",
                "CLIENT INFO",
                "CLIENT KILL",
                "READONLY",
                "CLUSTER INFO",
                "CLUSTER MEET",
                "CLUSTER MYSHARDID",
                "CLUSTER NODES",
                "CLUSTER REPLICAS",
                "CLUSTER RESET",
                "CLUSTER SET-CONFIG-EPOCH",
                "CLUSTER SLOTS",
                "CLUSTER SHARDS",
                "CLUSTER COUNT-FAILURE-REPORTS",
                "CLUSTER KEYSLOT",
                "COMMAND",
                "COMMAND COUNT",
                "COMMAND LIST",
                "COMMAND GETKEYS",
                "COMMAND GETKEYSANDFLAGS",
                "CONFIG GET",
                "DEBUG",
                "RANDOMKEY",
                "READONLY",
                "READWRITE",
                "TIME",
                "TFUNCTION LOAD",
                "TFUNCTION DELETE",
                "TFUNCTION LIST",
                "TFCALL",
                "TFCALLASYNC",
                "LATENCY HISTORY",
                "LATENCY LATEST",
                "LATENCY RESET",
                "MODULE LIST",
                "MODULE LOAD",
                "MODULE UNLOAD",
                "MODULE LOADEX",
            ],
            DEFAULT_NODE,
        ),
        list_keys_to_dict(
            [
                "BLESS SCAN",
                "FLUSHALL",
                "FLUSHDB",
                "FUNCTION DELETE",
                "FUNCTION FLUSH",
                "FUNCTION LIST",
                "FUNCTION LOAD",
                "FUNCTION RESTORE",
                "SCAN",
                "SCRIPT EXISTS",
                "SCRIPT FLUSH",
                "SCRIPT LOAD",
            ],
            PRIMARIES,
        ),
        list_keys_to_dict(["FUNCTION DUMP"], RANDOM),
        list_keys_to_dict(
            [
                "CLUSTER COUNTKEYSINSLOT",
                "CLUSTER DELSLOTS",
                "CLUSTER DELSLOTSRANGE",
                "CLUSTER GETKEYSINSLOT",
                "CLUSTER SETSLOT",
            ],
            SLOT_ID,
        ),
    )

    SEARCH_COMMANDS = (
        [
            "FT.CREATE",
            "FT.SEARCH",
            "FT.AGGREGATE",
            "FT.EXPLAIN",
            "FT.EXPLAINCLI",
            "FT,PROFILE",
            "FT.ALTER",
            "FT.DROPINDEX",
            "FT.ALIASADD",
            "FT.ALIASUPDATE",
            "FT.ALIASDEL",
            "FT.ALIASLIST",
            "FT.TAGVALS",
            "FT.SUGADD",
            "FT.SUGGET",
            "FT.SUGDEL",
            "FT.SUGLEN",
            "FT.SYNUPDATE",
            "FT.SYNDUMP",
            "FT.SPELLCHECK",
            "FT.DICTADD",
            "FT.DICTDEL",
            "FT.DICTDUMP",
            "FT.INFO",
            "FT._LIST",
            "FT.CONFIG",
            "FT.ADD",
            "FT.DEL",
            "FT.DROP",
            "FT.GET",
            "FT.MGET",
            "FT.SYNADD",
        ],
    )

    CLUSTER_COMMANDS_RESPONSE_CALLBACKS = {
        "CLUSTER SLOTS": parse_cluster_slots,
        "CLUSTER SHARDS": parse_cluster_shards,
        "CLUSTER MYSHARDID": parse_cluster_myshardid,
    }

    RESULT_CALLBACKS = dict_merge(
        list_keys_to_dict(["PUBSUB NUMSUB", "PUBSUB SHARDNUMSUB"], parse_pubsub_numsub),
        list_keys_to_dict(
            ["PUBSUB NUMPAT"], lambda command, res: sum(list(res.values()))
        ),
        list_keys_to_dict(
            ["KEYS", "PUBSUB CHANNELS", "PUBSUB SHARDCHANNELS"], merge_result
        ),
        list_keys_to_dict(
            [
                "PING",
                "CONFIG SET",
                "CONFIG REWRITE",
                "CONFIG RESETSTAT",
                "CLIENT SETNAME",
                "BGSAVE",
                "SLOWLOG RESET",
                "SAVE",
                "MEMORY PURGE",
                "CLIENT PAUSE",
                "CLIENT UNPAUSE",
            ],
            lambda command, res: all(res.values()) if isinstance(res, dict) else res,
        ),
        list_keys_to_dict(
            ["DBSIZE", "WAIT"],
            lambda command, res: sum(res.values()) if isinstance(res, dict) else res,
        ),
        list_keys_to_dict(
            ["CLIENT UNBLOCK"], lambda command, res: 1 if sum(res.values()) > 0 else 0
        ),
        list_keys_to_dict(["BLESS SCAN", "SCAN"], parse_scan_result),
        list_keys_to_dict(
            ["SCRIPT LOAD"], lambda command, res: list(res.values()).pop()
        ),
        list_keys_to_dict(
            ["SCRIPT EXISTS"], lambda command, res: [all(k) for k in zip(*res.values())]
        ),
        list_keys_to_dict(["SCRIPT FLUSH"], lambda command, res: all(res.values())),
    )

    ERRORS_ALLOW_RETRY = (
        ConnectionError,
        TimeoutError,
        ClusterDownError,
        SlotNotCoveredError,
    )

    # Connection errors that do not mean the node failed: the client's own pool
    # is exhausted, the server is at its maxclients limit, or the credentials
    # were rejected. Recycling connections or refreshing the topology cannot
    # repair them, so the cluster clients and their pipelines re-raise them
    # without either, and without a retry.
    NOT_NODE_FAILURE_ERRORS = (
        AuthenticationError,
        MaxConnectionsError,
        MaxClientsReachedError,
    )

    @staticmethod
    def _is_retryable_cluster_error(error: Exception) -> bool:
        """
        ``is_retryable`` for a cluster retry: never retry one of
        ``NOT_NODE_FAILURE_ERRORS``.
        """
        return not isinstance(error, AbstractRedisCluster.NOT_NODE_FAILURE_ERRORS)

    @staticmethod
    def _retry_backoff_delay(retry: AbstractRetry, failures: int) -> float:
        """
        The delay before the next attempt of a cluster retry loop, after
        ``failures`` failed attempts, as computed by the retry's backoff. A
        duck-typed retry policy with no backoff gives no delay.
        """
        backoff = getattr(retry, "_backoff", None)
        if backoff is None:
            return 0
        if failures == 1:
            # A new run of failures starts, as in Retry.call_with_retry
            backoff.reset()
        return backoff.compute(failures)

    def replace_default_node(self, target_node: "ClusterNode" = None) -> None:
        """Replace the default cluster node.
        A random cluster node will be chosen if target_node isn't passed, and primaries
        will be prioritized. The default node will not be changed if there are no other
        nodes in the cluster.

        Args:
            target_node (ClusterNode, optional): Target node to replace the default
            node. Defaults to None.
        """
        if target_node:
            self.nodes_manager.default_node = target_node
        else:
            curr_node = self.get_default_node()
            primaries = [node for node in self.get_primaries() if node != curr_node]
            if primaries:
                # Choose a primary if the cluster contains different primaries
                self.nodes_manager.default_node = random.choice(primaries)
            else:
                # Otherwise, choose a primary if the cluster contains different primaries
                replicas = [node for node in self.get_replicas() if node != curr_node]
                if replicas:
                    self.nodes_manager.default_node = random.choice(replicas)


class RedisCluster(
    AbstractRedisCluster, MaintNotificationsAbstractRedisCluster, RedisClusterCommands
):
    # Type discrimination marker for @overload self-type pattern
    _is_async_client: Literal[False] = False

    @classmethod
    def from_url(cls, url: str, **kwargs: Any) -> "RedisCluster":
        """
        Return a Redis client object configured from the given URL

        For example::

            redis://[[username]:[password]]@localhost:6379/0
            rediss://[[username]:[password]]@localhost:6379/0
            unix://[username@]/path/to/socket.sock?db=0[&password=password]

        Three URL schemes are supported:

        - `redis://` creates a TCP socket connection. See more at:
          <https://www.iana.org/assignments/uri-schemes/prov/redis>
        - `rediss://` creates a SSL wrapped TCP socket connection. See more at:
          <https://www.iana.org/assignments/uri-schemes/prov/rediss>
        - ``unix://``: creates a Unix Domain Socket connection.

        The username, password, hostname and path are passed through
        urllib.parse.unquote in order to replace any percent-encoded values
        with their corresponding characters. Querystring values are decoded
        by urllib.parse.parse_qs and are not unquoted again.

        There are several ways to specify a database number. The first value
        found will be used:

            1. A ``db`` querystring option, e.g. redis://localhost?db=0
            2. If using the redis:// or rediss:// schemes, the path argument
               of the url, e.g. redis://localhost/0
            3. A ``db`` keyword argument to this function.

        If none of these options are specified, the default db=0 is used.

        All querystring options are cast to their appropriate Python types.
        Boolean arguments can be specified with string values "True"/"False"
        or "Yes"/"No". Values that cannot be properly cast cause a
        ``ValueError`` to be raised. Once parsed, the querystring arguments
        and keyword arguments are passed to the ``ConnectionPool``'s
        class initializer. In the case of conflicting arguments, querystring
        arguments always win.

        """
        return cls(url=url, **kwargs)

    @deprecated_args(
        args_to_warn=["read_from_replicas"],
        reason="Please configure the 'load_balancing_strategy' instead",
        version="5.3.0",
    )
    @deprecated_args(
        args_to_warn=[
            "cluster_error_retry_attempts",
        ],
        reason="Please configure the 'retry' object instead",
        version="6.0.0",
    )
    def __init__(
        self,
        host: str | None = None,
        port: int = 6379,
        startup_nodes: List["ClusterNode"] | None = None,
        cluster_error_retry_attempts: int = DEFAULT_RETRY_COUNT,
        retry: Retry | None = None,
        require_full_coverage: bool = True,
        reinitialize_steps: int = 5,
        read_from_replicas: bool = False,
        load_balancing_strategy: "LoadBalancingStrategy | None" = None,
        dynamic_startup_nodes: bool = True,
        url: str | None = None,
        address_remap: Callable[[Tuple[str, int]], Tuple[str, int]] | None = None,
        cache: CacheInterface | None = None,
        cache_config: CacheConfig | None = None,
        event_dispatcher: EventDispatcher | None = None,
        policy_resolver: PolicyResolver | None = None,
        maint_notifications_config: MaintNotificationsConfig | None = None,
        metadata_resolver: MetadataResolver | None = None,
        topology_refresh_min_interval: float | None = None,
        **kwargs,
    ):
        """
        Initialize a new RedisCluster client.

        :param startup_nodes:
            List of nodes from which initial bootstrapping can be done
        :param host:
            Can be used to point to a startup node
        :param port:
            Can be used to point to a startup node
        :param require_full_coverage:
            When set to False (default value): the client will not require a
            full coverage of the slots. However, if not all slots are covered,
            and at least one node has 'cluster-require-full-coverage' set to
            'yes,' the server will throw a ClusterDownError for some key-based
            commands. See -
            https://redis.io/topics/cluster-tutorial#redis-cluster-configuration-parameters
            When set to True: all slots must be covered to construct the
            cluster client. If not all slots are covered, RedisClusterException
            will be thrown.
        :param read_from_replicas:
            @deprecated - please use load_balancing_strategy instead
            Enable read from replicas in READONLY mode. You can read possibly
            stale data.
            When set to true, read commands will be assigned between the
            primary and its replications in a Round-Robin manner.
        :param load_balancing_strategy:
            Enable read from replicas in READONLY mode and defines the load balancing
            strategy that will be used for cluster node selection.
            The data read from replicas is eventually consistent with the data in primary nodes.
        :param dynamic_startup_nodes:
            Set the RedisCluster's startup nodes to all of the discovered nodes.
            If true (default value), the cluster's discovered nodes will be used to
            determine the cluster nodes-slots mapping in the next topology refresh.
            It will remove the initial passed startup nodes if their endpoints aren't
            listed in the CLUSTER SLOTS output.
            If you use dynamic DNS endpoints for startup nodes but CLUSTER SLOTS lists
            specific IP addresses, it is best to set it to false.
        :param cluster_error_retry_attempts:
            @deprecated - Please configure the 'retry' object instead
            In case 'retry' object is set - this argument is ignored!

            Number of times to retry before raising an error when
            :class:`~.TimeoutError` or :class:`~.ConnectionError`, :class:`~.SlotNotCoveredError` or
            :class:`~.ClusterDownError` are encountered
        :param retry:
            A retry object that defines the retry strategy and the number of
            retries for the cluster client. Its backoff sets the delay before
            each retry of a command or a pipeline; one that failed with
            :class:`~.ClusterDownError` or :class:`~.SlotNotCoveredError` also
            waits a fixed 0.25 seconds before it. A topology refresh triggered
            by an error (connection errors, the ``reinitialize_steps`` MOVED
            threshold) is run by the first command attempt to start once it is
            due, at most once per ``topology_refresh_min_interval``; after
            refreshes that failed in a row, the next one waits as long as the
            backoff gives for that many failures, but at least
            ``topology_refresh_min_interval``. A command that failed with a
            connection error or a timeout gives up with
            :class:`~.RedisClusterUnreachableError` once a refresh that ended
            since reached no node, or when it runs out of retries while the
            last refresh did.
            Backoffs that keep state between calls
            (:class:`~.DecorrelatedJitterBackoff`) are not fully supported: the
            retry object is shared by every command and pipeline of the client,
            so concurrent retries reset and advance each other's backoff, and
            the delays can come out shorter or longer than configured.
        :param reinitialize_steps:
            Specifies the number of MOVED errors that need to occur before
            reinitializing the whole cluster topology. If a MOVED error occurs
            and the cluster does not need to be reinitialized on this current
            error handling, only the MOVED slot will be patched with the
            redirected node.
            To reinitialize the cluster on every MOVED error, set
            reinitialize_steps to 1.
            To avoid reinitializing the cluster on moved errors, set
            reinitialize_steps to 0. A negative value is not the same as 0: it
            works like its absolute value (-3 is the same as 3).
            Every MOVED error patches its slot, so the redirect goes to the new
            owner; the refresh is only asked for, and like every refresh
            triggered by an error, it is run by the next command attempt once
            due, at most once per ``topology_refresh_min_interval``.
        :param address_remap:
            An optional callable which, when provided with an internal network
            address of a node, e.g. a `(host, port)` tuple, will return the address
            where the node is reachable.  This can be used to map the addresses at
            which the nodes _think_ they are, to addresses at which a client may
            reach them, such as when they sit behind a proxy.

        :param policy_resolver:
            Decides the request/response policies each command is routed by - see
            `redis.commands.policies.PolicyResolver`. Defaults to a
            `StaticPolicyResolver` built for this client, which resolves the command
            metadata this library ships. A resolver built from a live `COMMAND` reply is a
            snapshot of the server it was read from, so give each client its own rather
            than sharing one across clients on different servers.
            This is the narrow routing view of `metadata_resolver`, which supersedes it:
            prefer `metadata_resolver`, which serves routing and every other
            command-metadata consumer from one object. When both are given this one still
            decides which nodes a command targets, so that its 7.1.0 behavior does not
            move. It does not decide anything the routing view cannot express: replica
            safety and client-side-cache eligibility keep coming from `metadata_resolver`,
            because a `CommandPolicies` record carries no `is_readonly` flag to answer them
            with.
        :param metadata_resolver:
            Serves the command metadata this client reads - see
            `redis.commands.metadata.MetadataResolver`. Routing is derived from it, and it
            is handed to every node's client, where it also decides which commands are
            eligible for client-side caching. Defaults to a `StaticMetadataResolver` built
            for this client, which resolves the command metadata this library ships; the
            library never reads `COMMAND` on its own behalf for this, so the default adds no
            round trips. Resolvers chain through `with_fallback`, first match wins, so one
            placed in front of `StaticMetadataResolver` overrides the commands it carries
            while the static records answer for everything else. To decide eligibility and
            routing from the connected server, pass a `DynamicMetadataResolver` built from a
            live `COMMAND` reply - use it with care, because reading that reply relies on a
            class in the private `redis._parsers` package. Note that a server-derived resolver
            decides routing here too, and the live tips route some commands differently from
            the shipped records. `MGET` is split by hash slot instead of raising for keys in
            different slots. `MSET`, `DEL` and `UNLINK` are split by hash slot too. A split
            `MSET` is not atomic: if one slot fails, the keys of the other slots are still
            written. `DBSIZE` and `KEYS` are sent to every primary instead of the default
            node. So pair such a resolver with an explicit
            `policy_resolver=StaticPolicyResolver()` to keep routing on the shipped records.
        :param maint_notifications_config:
            Configures the nodes connections to support maintenance notifications - see
            `redis.maint_notifications.MaintNotificationsConfig` for details.
            Only supported with RESP3.
            If not provided and protocol is RESP3, the maintenance notifications
            will be enabled by default (logic is included in the NodesManager
            initialization).
        :param topology_refresh_min_interval:
            The minimum number of seconds between two topology refreshes
            triggered by errors (connection errors, the ``reinitialize_steps``
            MOVED threshold, pipeline failures, pubsub repair). Requests made in
            between are collapsed into one refresh, run by the next command
            attempt once the interval has passed. After refreshes that failed in
            a row, the ``retry`` backoff can make the wait longer, never shorter.
            0 lets every requested refresh run at once. Must be finite and not negative.
            Server-pushed refreshes (SMIGRATED), the first initialization and the
            refresh a ``CLUSTERDOWN`` or an uncovered slot runs are not limited.
            Defaults to one second when not set.
        :**kwargs:
            Extra arguments that will be sent into Redis instance when created
            (See Official redis-py doc for supported kwargs - the only limitation
            is that you can't provide 'retry' object as part of kwargs.
            [https://github.com/andymccurdy/redis-py/blob/master/redis/client.py])
            Some kwargs are not supported and will raise a
            RedisClusterException:
                - db (Redis do not support database SELECT in cluster mode)

        """
        if startup_nodes is None:
            startup_nodes = []

        if "db" in kwargs:
            # Argument 'db' is not possible to use in cluster mode
            raise RedisClusterException(
                "Argument 'db' is not possible to use in cluster mode"
            )

        if "retry" in kwargs:
            # Argument 'retry' is not possible to be used in kwargs when in cluster mode
            # the kwargs are set to the lower level connections to the cluster nodes
            # and there we provide retry configuration without retries allowed.
            # The retries should be handled on cluster client level.
            raise RedisClusterException(
                "The 'retry' argument cannot be used in kwargs when running in cluster mode."
            )

        if kwargs.get("ssl") and not issubclass(
            kwargs.get("connection_class", SSLConnection), SSLConnection
        ):
            raise RedisClusterException(
                "The 'ssl' argument requires 'connection_class' to be an "
                "SSLConnection subclass"
            )

        if kwargs.pop("unix_socket_path", None) is not None:
            raise RedisClusterException(
                "RedisCluster does not currently support Unix Domain Socket connections"
            )

        if topology_refresh_min_interval is not None and (
            not math.isfinite(topology_refresh_min_interval)
            or topology_refresh_min_interval < 0
        ):
            raise RedisClusterException(
                "Argument 'topology_refresh_min_interval' must be a finite,"
                " non-negative number"
            )

        # Get the startup node/s
        from_url = False
        if url is not None:
            from_url = True
            url_options = parse_url(url)
            if "path" in url_options:
                raise RedisClusterException(
                    "RedisCluster does not currently support Unix Domain "
                    "Socket connections"
                )
            if "db" in url_options and url_options["db"] != 0:
                # Argument 'db' is not possible to use in cluster mode
                raise RedisClusterException(
                    "A ``db`` querystring option can only be 0 in cluster mode"
                )
            kwargs.update(url_options)
            host = kwargs.get("host")
            port = kwargs.get("port", port)
            startup_nodes.append(ClusterNode(host, port))
        elif host is not None and port is not None:
            startup_nodes.append(ClusterNode(host, port))
        elif len(startup_nodes) == 0:
            # No startup node was provided
            raise RedisClusterException(
                "RedisCluster requires at least one node to discover the "
                "cluster. Please provide one of the following:\n"
                "1. host and port, for example:\n"
                " RedisCluster(host='localhost', port=6379)\n"
                "2. list of startup nodes, for example:\n"
                " RedisCluster(startup_nodes=[ClusterNode('localhost', 6379),"
                " ClusterNode('localhost', 6378)])"
            )
        # Update the connection arguments
        # Whenever a new connection is established, RedisCluster's on_connect
        # method should be run
        # If the user passed on_connect function we'll save it and run it
        # inside the RedisCluster.on_connect() function
        self.user_on_connect_func = kwargs.pop("redis_connect_func", None)
        kwargs.update({"redis_connect_func": self.on_connect})
        kwargs = cleanup_kwargs(**kwargs)
        if retry:
            self.retry = retry
        else:
            self.retry = Retry(
                backoff=ExponentialWithJitterBackoff(
                    base=DEFAULT_RETRY_BASE, cap=DEFAULT_RETRY_CAP
                ),
                retries=cluster_error_retry_attempts,
            )

        self.encoder = Encoder(
            kwargs.get("encoding", "utf-8"),
            kwargs.get("encoding_errors", "strict"),
            kwargs.get("decode_responses", False),
        )
        protocol = kwargs.get("protocol", None)
        if (cache_config or cache) and not check_protocol_version(protocol, 3):
            raise RedisError("Client caching is only supported with RESP version 3")

        if (
            maint_notifications_config
            and maint_notifications_config.enabled
            and not check_protocol_version(protocol, 3)
        ):
            raise RedisError(
                "Maintenance notifications are only supported with RESP version 3"
            )
        if check_protocol_version(protocol, 3) and maint_notifications_config is None:
            maint_notifications_config = MaintNotificationsConfig()

        # Build the client-level HIMPORT registry once (always empty at construction)
        # and share the same object with every node pool, so the fieldset registry is
        # shared cluster-wide and runtime himport_prepare mutates one object. It is
        # handed to the NodesManager and injected onto each node's pool in
        # create_redis_node; it is deliberately NOT forwarded through connection_kwargs,
        # so nodes reuse the one shared object rather than each rebuilding their own.
        self._himport_registry = HImportRegistry()

        self.command_flags = self.__class__.COMMAND_FLAGS.copy()
        self.node_flags = self.__class__.NODE_FLAGS.copy()
        self.read_from_replicas = read_from_replicas
        self.load_balancing_strategy = load_balancing_strategy
        self.reinitialize_counter = 0
        self.reinitialize_steps = reinitialize_steps
        if event_dispatcher is None:
            self._event_dispatcher = EventDispatcher()
        else:
            self._event_dispatcher = event_dispatcher
        self.startup_nodes = startup_nodes

        # Built here rather than defaulted in the signature, so that each client owns its
        # resolver and the memos it accumulates are released with the client. The one object
        # is shared with every node's client below, so a cluster resolves command metadata -
        # routing and cache eligibility both - from a single source of truth.
        if metadata_resolver is None:
            self._metadata_resolver: MetadataResolver = StaticMetadataResolver()
        else:
            self._metadata_resolver = metadata_resolver

        self.nodes_manager = NodesManager(
            startup_nodes=startup_nodes,
            from_url=from_url,
            require_full_coverage=require_full_coverage,
            dynamic_startup_nodes=dynamic_startup_nodes,
            address_remap=address_remap,
            cache=cache,
            cache_config=cache_config,
            metadata_resolver=self._metadata_resolver,
            event_dispatcher=self._event_dispatcher,
            maint_notifications_config=maint_notifications_config,
            himport_registry=self._himport_registry,
            topology_refresh_min_interval=topology_refresh_min_interval,
            **kwargs,
        )

        cluster_response_callbacks = dict(
            self.__class__.CLUSTER_COMMANDS_RESPONSE_CALLBACKS
        )
        legacy_responses = kwargs.get("legacy_responses", True)
        protocol = kwargs.get("protocol")
        if not legacy_responses:
            cluster_response_callbacks["CLUSTER SHARDS"] = parse_cluster_shards_unified
        elif protocol is None:
            cluster_response_callbacks["CLUSTER SHARDS"] = (
                parse_cluster_shards_with_str_keys
            )
        self.cluster_response_callbacks = CaseInsensitiveDict(
            cluster_response_callbacks
        )
        self.result_callbacks = CaseInsensitiveDict(self.__class__.RESULT_CALLBACKS)

        # For backward compatibility, mapping from existing policies to new one
        self._command_flags_mapping: dict[str, Union[RequestPolicy, ResponsePolicy]] = {
            self.__class__.RANDOM: RequestPolicy.DEFAULT_KEYLESS,
            self.__class__.PRIMARIES: RequestPolicy.ALL_SHARDS,
            self.__class__.ALL_NODES: RequestPolicy.ALL_NODES,
            self.__class__.REPLICAS: RequestPolicy.ALL_REPLICAS,
            self.__class__.DEFAULT_NODE: RequestPolicy.DEFAULT_NODE,
            SLOT_ID: RequestPolicy.DEFAULT_KEYED,
        }

        # ``policy_resolver`` is the routing view of a metadata resolver, so the two
        # arguments overlap. Resolved by precedence rather than by rejecting the
        # combination, because a user migrating from one to the other will legitimately pass
        # both: an explicit ``policy_resolver`` - the extension point that shipped in 7.1.0
        # - keeps deciding which nodes a command targets, and otherwise those policies are
        # derived from the metadata resolver.
        #
        # The precedence covers the routing view only. Replica safety and cache eligibility
        # are read from ``_metadata_resolver`` either way, because the projection a policy
        # resolver serves drops the flags they are decided from - a ``CommandPolicies``
        # record has no ``is_readonly``. So "ignores metadata_resolver" below means for the
        # target-node decision, not for the record as a whole.
        if policy_resolver is None:
            self._policy_resolver: PolicyResolver = StaticPolicyResolver(
                metadata_resolver=self._metadata_resolver
            )
        else:
            self._policy_resolver = policy_resolver
            if metadata_resolver is not None:
                logger.debug(
                    "Both policy_resolver and metadata_resolver were given; the nodes a "
                    "command targets resolve through policy_resolver and ignore "
                    "metadata_resolver. Replica safety and client-side-cache eligibility "
                    "still resolve through metadata_resolver."
                )
        self.commands_parser = CommandsParser(self)

        # Node where FT.AGGREGATE command is executed.
        self._aggregate_nodes = None
        self._lock = threading.RLock()

        MaintNotificationsAbstractRedisCluster.__init__(
            self, maint_notifications_config, **kwargs
        )

    def __enter__(self):
        return self

    def __exit__(self, exc_type, exc_value, traceback):
        self.close()

    def __del__(self):
        try:
            self.close()
        except Exception:
            pass

    def disconnect_connection_pools(self):
        for node in self.get_nodes():
            if node.redis_connection:
                try:
                    node.redis_connection.connection_pool.disconnect()
                except OSError:
                    # Client was already disconnected. do nothing
                    pass

    def on_connect(self, connection):
        """
        Initialize the connection, authenticate and select a database and send
         READONLY if it is set during object initialization.
        """
        connection.on_connect()

        if self.read_from_replicas or self.load_balancing_strategy:
            # Sending READONLY command to server to configure connection as
            # readonly. Since each cluster node may change its server type due
            # to a failover, we should establish a READONLY connection
            # regardless of the server type. If this is a primary connection,
            # READONLY would not affect executing write commands.
            connection.send_command("READONLY")
            if str_if_bytes(connection.read_response()) != "OK":
                raise ConnectionError("READONLY command failed")

        if self.user_on_connect_func is not None:
            self.user_on_connect_func(connection)

    def get_redis_connection(self, node: "ClusterNode") -> Redis:
        if not node.redis_connection:
            with self._lock:
                if not node.redis_connection:
                    self.nodes_manager.create_redis_connections([node])
        return node.redis_connection

    def get_node(self, host=None, port=None, node_name=None):
        return self.nodes_manager.get_node(host, port, node_name)

    def get_primaries(self):
        return self.nodes_manager.get_nodes_by_server_type(PRIMARY)

    def get_replicas(self):
        return self.nodes_manager.get_nodes_by_server_type(REPLICA)

    def get_random_node(self):
        return random.choice(list(self.nodes_manager.nodes_cache.values()))

    def get_keyless_target_node(self, command_name: str) -> "ClusterNode":
        """
        Returns the node a keyless command is routed to: a random node when replica reads
        are enabled and the command is safe to serve from a replica, a random primary
        otherwise.

        A replicas-only ``load_balancing_strategy`` is honored by picking from the replicas
        alone, so a strategy that asks for replicas cannot land on a primary here. The
        strategy is not applied any further than that: the rest of it is an index into one
        shard's node list and a round-robin counter kept per primary name, and a keyless
        command has no shard to index - so the pick is uniform over the eligible nodes.

        Falls back to the whole node set when the cluster has no replicas to pick from,
        which is every primary. That is also the answer for the two strategies that
        include the primary, and for ``read_from_replicas`` on its own, which is what this
        method has returned for a replica-safe command since 7.1.0.
        """
        replica_safe = (
            self.read_from_replicas or self.load_balancing_strategy is not None
        ) and self._is_replica_safe(command_name)
        if replica_safe:
            if self.load_balancing_strategy in _REPLICAS_ONLY_STRATEGIES:
                replicas = self.get_replicas()
                if replicas:
                    return random.choice(replicas)

            return self.get_random_node()

        return self.get_random_primary_node()

    @deprecated_function(
        version="8.2.0",
        reason="Use get_keyless_target_node() instead.",
    )
    def get_random_primary_or_all_nodes(self, command_name: str) -> "ClusterNode":
        """
        Returns random primary or all nodes depends on READONLY mode.

        Deprecated alias of :meth:`get_keyless_target_node`. Kept so the name that has
        been public since 7.1.0 keeps working; it answers from the metadata resolver just
        as the new name does.
        """
        return self.get_keyless_target_node(command_name)

    def _is_replica_safe(self, command_name: str) -> bool:
        return self._metadata_resolver.is_replica_safe(command_name)

    def get_nodes(self):
        return list(self.nodes_manager.nodes_cache.values())

    def get_node_from_key(self, key, replica=False):
        """
        Get the node that holds the key's slot.
        If replica set to True but the slot doesn't have any replicas, None is
        returned.
        """
        slot = self.keyslot(key)
        slot_cache = self.nodes_manager.slots_cache.get(slot)
        if slot_cache is None or len(slot_cache) == 0:
            raise SlotNotCoveredError(f'Slot "{slot}" is not covered by the cluster.')
        if replica and len(self.nodes_manager.slots_cache[slot]) < 2:
            return None
        elif replica:
            node_idx = 1
        else:
            # primary
            node_idx = 0

        return slot_cache[node_idx]

    def get_default_node(self):
        """
        Get the cluster's default node
        """
        return self.nodes_manager.default_node

    def get_nodes_from_slot(self, command: str, *args):
        """
        Returns a list of nodes that hold the specified keys' slots.
        """
        # get the node that holds the key's slot
        slot = self.determine_slot(*args)
        replica_safe = (
            self.read_from_replicas or self.load_balancing_strategy is not None
        ) and self._is_replica_safe(command)
        return [
            self.nodes_manager.get_node_from_slot(
                slot,
                replica_safe,
                self.load_balancing_strategy if replica_safe else None,
            )
        ]

    def _get_node_from_slot(self, command: str, slot: int) -> "ClusterNode":
        """
        Returns the node a command for the given slot is sent to, a replica when the
        command is replica safe and the client reads from replicas - for a command whose
        slot is already known, so its keys are not hashed again.
        """
        replica_safe = (
            self.read_from_replicas or self.load_balancing_strategy is not None
        ) and self._is_replica_safe(command)
        return self.nodes_manager.get_node_from_slot(
            slot,
            replica_safe,
            self.load_balancing_strategy if replica_safe else None,
        )

    def _split_multi_shard_command(self, *args) -> Optional[List[_MultiShardSplit]]:
        """
        Splits a command with the MULTI_SHARD request policy into one command per hash
        slot of its keys - see ``_split_by_slot``.
        """
        return _split_by_slot(
            args, self.commands_parser.commands.get(args[0].lower()), self.keyslot
        )

    def _execute_multi_shard_command(
        self,
        command: str,
        splits: List[_MultiShardSplit],
        response_policy: ResponsePolicy,
        **kwargs,
    ):
        """
        Sends the commands of a split MULTI_SHARD command in one pipeline and merges the
        replies - see ``_merge_multi_shard_replies``.

        The pipeline batches the commands per node, so the command costs one round trip
        per node rather than one per slot. Each command names the node holding its slot,
        so the pipeline does not split it again, and a command that fails is retried on its
        own, routed by its keys: the pipeline retries a connection error or a redirection,
        and the errors only the client retries - CLUSTERDOWN, or a slot the client knows
        no node for - are resent here, with the retries of a command sent on its own. A
        slot that succeeded is therefore not sent again, which would run a write twice
        and change what a summed reply counts. The failed slots are resent one at a time.
        """
        # Run a topology refresh an earlier error asked for first, as the retry loop of a
        # command sent on its own does, so the slots are routed by the refreshed topology
        if self.nodes_manager._refresh_requested:
            self.nodes_manager._run_requested_refresh(self.retry)
        replica_safe = (
            self.read_from_replicas or self.load_balancing_strategy is not None
        ) and self._is_replica_safe(command)
        load_balancing_strategy = self.load_balancing_strategy if replica_safe else None
        pipe = self.pipeline()
        replies: List[Any] = [None] * len(splits)
        # The node each slot's command is queued for. None for a slot that is not queued
        # or is resent: its error is recorded by the command that raised it.
        nodes: List[Optional[ClusterNode]] = [None] * len(splits)
        for index, (slot, slot_args, _, keys) in enumerate(splits):
            try:
                nodes[index] = self.nodes_manager.get_node_from_slot(
                    slot, replica_safe, load_balancing_strategy
                )
            except SlotNotCoveredError as e:
                replies[index] = e
                continue
            pipe.execute_command(
                *slot_args, target_nodes=[nodes[index]], **_with_keys(kwargs, keys)
            )

        queued = [index for index, node in enumerate(nodes) if node is not None]
        for index, reply in zip(queued, pipe.execute(raise_on_error=False)):
            replies[index] = reply
        for index, ((_, slot_args, _, keys), reply) in enumerate(zip(splits, replies)):
            if isinstance(reply, self.ERRORS_ALLOW_RETRY) and not isinstance(
                reply, ClusterPipeline.ERRORS_ALLOW_RETRY
            ):
                nodes[index] = None
                try:
                    replies[index] = self.execute_command(
                        *slot_args, **_with_keys(kwargs, keys)
                    )
                except RedisError as e:
                    replies[index] = e

        slot_replies: Dict[int, Any] = {}
        for index, ((slot, _, _, _), reply) in enumerate(zip(splits, replies)):
            if isinstance(reply, BaseException):
                # A command sent on its own counts the error it fails with. The pipeline
                # counts none, so an error read from it is counted here; one a retry
                # raised carries the connection its command already counted it on.
                node = nodes[index]
                if node is not None and not hasattr(reply, "connection"):
                    self._record_error_metric(
                        error=reply, connection=node, is_internal=False
                    )
                raise reply
            slot_replies[slot] = reply
        return _merge_multi_shard_replies(slot_replies, splits, response_policy)

    def _execute_multi_shard_command_per_slot(
        self,
        command: str,
        splits: List[_MultiShardSplit],
        response_policy: ResponsePolicy,
        slot_replies: Dict[int, Any],
        **kwargs,
    ):
        """
        Sends each command of a split MULTI_SHARD command to the node holding its slot on
        its own, and merges the replies - see ``_merge_multi_shard_replies``. Used instead
        of ``_execute_multi_shard_command`` when the client caches replies: a pipeline
        never reads the client-side cache, while a command sent on its own may be answered
        from it.

        ``slot_replies`` holds the replies of the slots that already succeeded. The caller
        keeps it across its retry attempts, so a retry resends only the slots that failed:
        resending one that succeeded would run a write twice and change what a summed reply
        counts. A slot is fixed by its keys, so it names the same command on every attempt,
        while its node is looked up again in case the topology changed.
        """
        replica_safe = (
            self.read_from_replicas or self.load_balancing_strategy is not None
        ) and self._is_replica_safe(command)
        load_balancing_strategy = self.load_balancing_strategy if replica_safe else None
        for slot, slot_args, _, keys in splits:
            if slot in slot_replies:
                continue
            node = self.nodes_manager.get_node_from_slot(
                slot, replica_safe, load_balancing_strategy
            )
            slot_replies[slot] = self._execute_command(
                node, *slot_args, **_with_keys(kwargs, keys)
            )

        return _merge_multi_shard_replies(slot_replies, splits, response_policy)

    def get_special_nodes(self) -> Optional[list["ClusterNode"]]:
        """
        Returns a list of nodes for commands with a special policy.
        """
        if not self._aggregate_nodes:
            raise RedisClusterException(
                "Cannot execute FT.CURSOR commands without FT.AGGREGATE"
            )

        return self._aggregate_nodes

    def get_random_primary_node(self) -> "ClusterNode":
        """
        Returns a random primary node
        """
        return random.choice(self.get_primaries())

    def set_default_node(self, node):
        """
        Set the default node of the cluster.
        :param node: 'ClusterNode'
        :return True if the default node was set, else False
        """
        if node is None or self.get_node(node_name=node.name) is None:
            return False
        self.nodes_manager.default_node = node
        return True

    def set_retry(self, retry: Retry) -> None:
        self.retry = retry

    def monitor(self, target_node=None):
        """
        Returns a Monitor object for the specified target node.
        The default cluster node will be selected if no target node was
        specified.
        Monitor is useful for handling the MONITOR command to the redis server.
        next_command() method returns one command from monitor
        listen() method yields commands from monitor.
        """
        if target_node is None:
            target_node = self.get_default_node()
        if target_node.redis_connection is None:
            raise RedisClusterException(
                f"Cluster Node {target_node.name} has no redis_connection"
            )
        return target_node.redis_connection.monitor()

    def pubsub(
        self,
        node: "ClusterNode | None" = None,
        host: str | None = None,
        port: int | None = None,
        **kwargs: Any,
    ) -> "ClusterPubSub":
        """
        Allows passing a ClusterNode, or host&port, to get a pubsub instance
        connected to the specified node
        """
        return ClusterPubSub(self, node=node, host=host, port=port, **kwargs)

    def keyspace_notifications(
        self,
        key_prefix: Union[str, bytes, None] = None,
        ignore_subscribe_messages: bool = True,
    ) -> "ClusterKeyspaceNotifications":
        """
        Return a :class:`~redis.keyspace_notifications.ClusterKeyspaceNotifications`
        object for subscribing to keyspace and keyevent notifications across
        all primary nodes in the cluster.

        Note: Keyspace notifications must be enabled on all Redis cluster nodes
        via the ``notify-keyspace-events`` configuration option.

        Args:
            key_prefix: Optional prefix to filter and strip from keys in
                        notifications.
            ignore_subscribe_messages: If True, subscribe/unsubscribe
                                      confirmations are not returned by
                                      get_message/listen.
        """
        from redis.keyspace_notifications import ClusterKeyspaceNotifications

        return ClusterKeyspaceNotifications(
            self,
            key_prefix=key_prefix,
            ignore_subscribe_messages=ignore_subscribe_messages,
        )

    def pipeline(self, transaction=None, shard_hint=None):
        """
        Cluster impl:
            Pipelines do not work in cluster mode the same way they
            do in normal mode. Create a clone of this object so
            that simulating pipelines will work correctly. Each
            command will be called directly when used and
            when calling execute() will only return the result stack.
        """
        if shard_hint:
            raise RedisClusterException("shard_hint is deprecated in cluster mode")

        return ClusterPipeline(
            nodes_manager=self.nodes_manager,
            commands_parser=self.commands_parser,
            startup_nodes=self.nodes_manager.startup_nodes,
            result_callbacks=self.result_callbacks,
            cluster_response_callbacks=self.cluster_response_callbacks,
            read_from_replicas=self.read_from_replicas,
            load_balancing_strategy=self.load_balancing_strategy,
            reinitialize_steps=self.reinitialize_steps,
            retry=self.retry,
            lock=self._lock,
            transaction=transaction,
            # Routing must not change just because the commands go through a pipeline, so the
            # pipeline resolves through the same objects the client does.
            policy_resolver=self._policy_resolver,
            metadata_resolver=self._metadata_resolver,
            event_dispatcher=self._event_dispatcher,
        )

    def lock(
        self,
        name,
        timeout=None,
        sleep=0.1,
        blocking=True,
        blocking_timeout=None,
        lock_class=None,
        thread_local=True,
        raise_on_release_error: bool = True,
    ):
        """
        Return a new Lock object using key ``name`` that mimics
        the behavior of threading.Lock.

        If specified, ``timeout`` indicates a maximum life for the lock.
        By default, it will remain locked until release() is called.

        ``sleep`` indicates the amount of time to sleep per loop iteration
        when the lock is in blocking mode and another client is currently
        holding the lock.

        ``blocking`` indicates whether calling ``acquire`` should block until
        the lock has been acquired or to fail immediately, causing ``acquire``
        to return False and the lock not being acquired. Defaults to True.
        Note this value can be overridden by passing a ``blocking``
        argument to ``acquire``.

        ``blocking_timeout`` indicates the maximum amount of time in seconds to
        spend trying to acquire the lock. A value of ``None`` indicates
        continue trying forever. ``blocking_timeout`` can be specified as a
        float or integer, both representing the number of seconds to wait.

        ``lock_class`` forces the specified lock implementation. Note that as
        of redis-py 3.0, the only lock class we implement is ``Lock`` (which is
        a Lua-based lock). So, it's unlikely you'll need this parameter, unless
        you have created your own custom lock class.

        ``thread_local`` indicates whether the lock token is placed in
        thread-local storage. By default, the token is placed in thread local
        storage so that a thread only sees its token, not a token set by
        another thread. Consider the following timeline:

            time: 0, thread-1 acquires `my-lock`, with a timeout of 5 seconds.
                     thread-1 sets the token to "abc"
            time: 1, thread-2 blocks trying to acquire `my-lock` using the
                     Lock instance.
            time: 5, thread-1 has not yet completed. redis expires the lock
                     key.
            time: 5, thread-2 acquired `my-lock` now that it's available.
                     thread-2 sets the token to "xyz"
            time: 6, thread-1 finishes its work and calls release(). if the
                     token is *not* stored in thread local storage, then
                     thread-1 would see the token value as "xyz" and would be
                     able to successfully release the thread-2's lock.

        ``raise_on_release_error`` indicates whether to raise an exception when
        the lock is no longer owned when exiting the context manager. By default,
        this is True, meaning an exception will be raised. If False, the warning
        will be logged and the exception will be suppressed.

        In some use cases it's necessary to disable thread local storage. For
        example, if you have code where one thread acquires a lock and passes
        that lock instance to a worker thread to release later. If thread
        local storage isn't disabled in this case, the worker thread won't see
        the token set by the thread that acquired the lock. Our assumption
        is that these cases aren't common and as such default to using
        thread local storage."""
        if lock_class is None:
            lock_class = Lock
        return lock_class(
            self,
            name,
            timeout=timeout,
            sleep=sleep,
            blocking=blocking,
            blocking_timeout=blocking_timeout,
            thread_local=thread_local,
            raise_on_release_error=raise_on_release_error,
        )

    def set_response_callback(self, command, callback):
        """Set a custom Response Callback"""
        self.cluster_response_callbacks[command] = callback

    def _resolve_command_policies(
        self, *args, target_nodes_specified: bool = False
    ) -> Tuple[str, CommandPolicies | CommandMetadata, int | None]:
        """
        Resolves the policies a command routes and aggregates by, and the slot of its
        keys when finding the policies took computing it.

        Returns the name the policies were decided by along with the record, because the
        name a command is known by is not always ``args[0]``: a container command is
        keyed by both of its words, and the flag tables are keyed in upper case.

        The name is normalized before any branch, so one command answers with one name
        however it got here. The result callbacks are keyed in upper case, so a name that
        kept the caller's spelling on only some paths would fire them on only some paths -
        ``execute_command("dbsize")`` would be summed and ``execute_command("dbsize",
        target_nodes=...)`` would not.

        First choice is the policy resolver. When it does not know the command, the
        fallbacks are the command's ``COMMAND_FLAGS`` entry and then whether the command
        carries a key. ``target_nodes_specified`` says the caller picked the targets, as
        named nodes or as a nodes flag.

        That last fallback computes the command's slot, which is returned so the caller
        can pass it to ``_determine_nodes`` instead of computing it again. Every other
        branch returns ``None`` for the slot.
        """
        command = args[0].upper()
        if len(args) >= 2 and f"{args[0]} {args[1]}".upper() in self.command_flags:
            command = f"{args[0]} {args[1]}".upper()

        if target_nodes_specified:
            # The caller picked its targets - named nodes, or a nodes flag that
            # ``_determine_nodes`` resolves - so nothing is routed from here, and the
            # command's own aggregation must not apply either. A response policy resolved
            # for the whole cluster (``ONE_SUCCEEDED``, an ``AGG_*``) would short-circuit
            # the loop over the nodes the caller picked, or fold their replies into one.
            # Answer with the record that aggregates nothing, and skip the resolver: with
            # the targets given, neither of its answers is used.
            return command, _DEFAULT_KEYLESS_METADATA, None

        policies = self._policy_resolver.resolve(args[0].lower())
        if policies:
            return command, policies, None

        command_flag = self.command_flags.get(command)
        if command_flag:
            if command_flag in self._command_flags_mapping:
                return (
                    command,
                    _METADATA_BY_REQUEST_POLICY[
                        self._command_flags_mapping[command_flag]
                    ],
                    None,
                )
            return command, _DEFAULT_KEYLESS_METADATA, None

        # Unflagged and unresolved, so the command routes by its key. Without a default
        # node the topology is not known yet and there is no slot to route by.
        if not self.get_default_node():
            return command, _DEFAULT_KEYLESS_METADATA, None

        slot = self.determine_slot(*args)
        if slot is None:
            return command, _DEFAULT_KEYLESS_METADATA, None

        return command, _DEFAULT_KEYED_METADATA, slot

    def _determine_nodes(
        self,
        *args,
        request_policy: RequestPolicy | None = None,
        slot: int | None = None,
        **kwargs,
    ) -> List["ClusterNode"]:
        """
        Determines a nodes the command should be executed on.

        The caller resolves the command's own policy - see
        ``_resolve_command_policies`` - so the only decision left here is an explicit
        nodes flag, which overrides it. ``slot`` is the slot that resolution already
        computed, if it did, so a keyed command is not hashed twice.
        """
        command = args[0].upper()
        if len(args) >= 2 and f"{args[0]} {args[1]}".upper() in self.command_flags:
            command = f"{args[0]} {args[1]}".upper()

        nodes_flag = kwargs.pop("nodes_flag", None)
        if nodes_flag and self._is_nodes_flag(nodes_flag):
            # nodes flag passed by the user
            if nodes_flag in self._command_flags_mapping:
                request_policy = self._command_flags_mapping[nodes_flag]

        if request_policy is None:
            raise RedisClusterException(
                "No targets were found to execute "
                f"{truncate_text(command_text(args))} command on"
            )

        if slot is not None:
            # Only the keyed fallback of ``_resolve_command_policies`` computes a slot
            nodes = [self._get_node_from_slot(command, slot)]
        else:
            nodes = _REQUEST_POLICY_CALLBACKS[request_policy](self, command, *args)

        if args[0].lower() == "ft.aggregate":
            self._aggregate_nodes = nodes

        return nodes

    def keyslot(self, key):
        """
        Calculate keyslot for a given key.
        See Keys distribution model in https://redis.io/topics/cluster-spec
        """
        k = self.encoder.encode(key)
        return key_slot(k)

    # HIMPORT orchestration. PREPARE/DISCARD/DISCARDALL mutate the one shared
    # HImportRegistry exactly once (every node pool references the same object, so the
    # change is visible cluster-wide and applied lazily per node). SET routes by key
    # slot to the owning primary and reuses that node's standalone himport_set (lazy
    # PREPARE bundled with SET). See ``.agents/himport_client_support_spec.md``.

    @property
    def himport_registry(self) -> HImportRegistry:
        """The cluster-wide HIMPORT fieldset registry (empty if none was declared).

        Read-only: the registry is mutated only through the HIMPORT command methods.
        """
        return self._himport_registry

    @experimental_method()
    def himport_prepare(self, fieldset_name: str, fields: Iterable[FieldT]) -> bool:
        """Declare an HIMPORT fieldset cluster-wide (shared registry, applied lazily)."""
        self._himport_registry.prepare(fieldset_name, fields)
        return True

    @experimental_method()
    def himport_discard(self, fieldset_name: str) -> int:
        """Remove an HIMPORT fieldset cluster-wide (shared registry, applied lazily)."""
        return 1 if self._himport_registry.discard(fieldset_name) else 0

    @experimental_method()
    def himport_discard_all(self) -> int:
        """Remove all HIMPORT fieldsets cluster-wide (shared registry, applied lazily)."""
        return self._himport_registry.discard_all()

    def _get_command_keys(self, *args):
        """
        Get the keys in the command. If the command has no keys in it, None is
        returned.

        NOTE: Due to a bug in redis<7.0, this function does not work properly
        for EVAL or EVALSHA when the `numkeys` arg is 0.
         - issue: https://github.com/redis/redis/issues/9493
         - fix: https://github.com/redis/redis/pull/9733

        So, don't use this function with EVAL or EVALSHA.

        Raises:
            RedisClusterException: If the cluster has no default node to resolve
                the keys against, which is the case before the slots cache is
                first populated and after the client is closed.
        """
        default_node = self.get_default_node()
        if default_node is None:
            # The keys are unknown rather than absent: there is no node to resolve them
            # against. Say that, rather than reporting a missing key the caller did
            # supply, or raising AttributeError from in here.
            #
            # The async stack needs no counterpart: its parser holds the node it
            # was initialized with and never reads the default node.
            raise RedisClusterException(
                "The cluster has no default node to resolve the keys of this "
                "command against. The client may be closed, or not initialized "
                f"yet.\nCommand: {truncate_text(command_text(args))}"
            )

        return self.commands_parser.get_keys(default_node.redis_connection, *args)

    def determine_slot(self, *args) -> Optional[int]:
        """
        Figure out what slot to use based on args.

        Raises a RedisClusterException if there's a missing key and we can't
            determine what slots to map the command to; or, if the keys don't
            all map to the same key slot; or, when the keys have to be resolved
            through ``_get_command_keys``, if the cluster has no default node to
            resolve them against.

        Returns the slot as an ``int``, which is what the declared return type has always
        promised and what the slot map is keyed by. A command carrying its slot as an
        argument - the ``SLOT_ID`` group - is therefore cast rather than returned verbatim,
        so a caller that spelled the slot as a string gets a usable slot instead of a
        ``KeyError`` from ``get_node_from_slot``.
        """
        command = args[0]
        if self.command_flags.get(command.upper()) == SLOT_ID:
            # The command contains the slot ID. The flag table is keyed in upper case, so
            # the lookup is normalized - a raw ``execute_command("cluster countkeysinslot",
            # ...)`` names the same command as the spelling the command method sends.
            return int(args[1])

        # Get the keys in the command

        # CLIENT TRACKING is a special case.
        # It doesn't have any keys, it needs to be sent to the provided nodes
        # By default it will be sent to all nodes.
        if command.upper() == "CLIENT TRACKING":
            return None

        # EVAL and EVALSHA are common enough that it's wasteful to go to the
        # redis server to parse the keys. Besides, there is a bug in redis<7.0
        # where `self._get_command_keys()` fails anyway. So, we special case
        # EVAL/EVALSHA, and their read-only variants, which take the same arguments.
        if command.upper() in _EVAL_COMMANDS:
            # command syntax: EVAL "script body" num_keys ...
            if len(args) <= 2:
                raise RedisClusterException(
                    f"Invalid args in command: {truncate_text(command_text(args))}"
                )
            num_actual_keys = int(args[2])
            eval_keys = args[3 : 3 + num_actual_keys]
            # if there are 0 keys, that means the script can be run on any node
            # so we can just return a random slot
            if len(eval_keys) == 0:
                return random.randrange(0, REDIS_CLUSTER_HASH_SLOTS)
            keys = eval_keys
        else:
            keys = self._get_command_keys(*args)
            if keys is None or len(keys) == 0:
                # FCALL can call a function with 0 keys, that means the function
                #  can be run on any node so we can just return a random slot
                if command.upper() in ("FCALL", "FCALL_RO"):
                    return random.randrange(0, REDIS_CLUSTER_HASH_SLOTS)
                raise RedisClusterException(
                    "No way to dispatch this command to Redis Cluster. "
                    "Missing key.\nYou can execute the command by specifying "
                    f"target nodes.\nCommand: {truncate_text(command_text(args))}"
                )

        return self._slot_of_keys(command, keys)

    def _slot_of_keys(self, command: str, keys: List[Any] | Tuple[Any, ...]) -> int:
        """
        Returns the slot the given keys of a command map to.

        Raises a RedisClusterException if the keys don't all map to the same key slot.
        """
        # single key command
        if len(keys) == 1:
            return self.keyslot(keys[0])

        # multi-key command; we need to make sure all keys are mapped to
        # the same slot
        slots = {self.keyslot(key) for key in keys}
        if len(slots) != 1:
            raise RedisClusterException(
                f"{command} - all keys must map to the same key slot"
            )

        return slots.pop()

    def get_encoder(self):
        """
        Get the connections' encoder
        """
        return self.encoder

    def get_connection_kwargs(self):
        """
        Get the connections' key-word arguments
        """
        return self.nodes_manager.connection_kwargs

    def _is_nodes_flag(self, target_nodes):
        return isinstance(target_nodes, str) and target_nodes in self.node_flags

    def _parse_target_nodes(self, target_nodes):
        if isinstance(target_nodes, list):
            nodes = target_nodes
        elif isinstance(target_nodes, ClusterNode):
            # Supports passing a single ClusterNode as a variable
            nodes = [target_nodes]
        elif isinstance(target_nodes, dict):
            # Supports dictionaries of the format {node_name: node}.
            # It enables to execute commands with multi nodes as follows:
            # rc.cluster_save_config(rc.get_primaries())
            nodes = target_nodes.values()
        else:
            raise TypeError(
                "target_nodes type can be one of the following: "
                "node_flag (PRIMARIES, REPLICAS, RANDOM, ALL_NODES),"
                "ClusterNode, list<ClusterNode>, or dict<any, ClusterNode>. "
                f"The passed type is {type(target_nodes)}"
            )
        return nodes

    def execute_command(self, *args, **kwargs):
        return self._internal_execute_command(*args, **kwargs)

    def _internal_execute_command(self, *args, **kwargs):
        """
        Wrapper for ERRORS_ALLOW_RETRY error handling.

        It will try the number of times specified by the retries property from
        config option "self.retry" which defaults to 10 unless manually
        configured.

        If it reaches the number of times, the command will raise the exception

        Key argument :target_nodes: can be passed with the following types:
            nodes_flag: PRIMARIES, REPLICAS, ALL_NODES, RANDOM
            ClusterNode
            list<ClusterNode>
            dict<Any, ClusterNode>
        """
        target_nodes_specified = False
        is_default_node = False
        target_nodes = None
        passed_targets = kwargs.pop("target_nodes", None)
        nodes_flag = False
        if passed_targets is not None:
            nodes_flag = self._is_nodes_flag(passed_targets)
            if not nodes_flag and not (
                isinstance(passed_targets, (list, dict, str)) and not passed_targets
            ):
                target_nodes = self._parse_target_nodes(passed_targets)
                target_nodes_specified = True

        # A nodes flag picks the targets too: ``_determine_nodes`` resolves it, and the
        # command's own aggregation must not apply to the replies
        command, command_policies, slot = self._resolve_command_policies(
            *args, target_nodes_specified=target_nodes_specified or nodes_flag
        )

        # If an error that allows retrying was thrown, a refresh of the nodes
        # and slots cache was requested; it is run by the next attempt, of any
        # command, once due. We will retry executing the command with
        # the updated cluster setup only when the target nodes can be
        # determined again with the new cache tables. Therefore, when target
        # nodes were passed to this function, we cannot retry the command
        # execution since the nodes may not be valid anymore after the tables
        # were reinitialized. So in case of passed target nodes,
        # retry_attempts will be set to 0.
        retry_attempts = 0 if target_nodes_specified else self.retry.get_retries()
        # Add one for the first execution
        execute_attempts = 1 + retry_attempts
        failure_count = 0

        # Start timing for observability
        start_time = time.monotonic()

        # The error the previous attempt failed with, and when the last refresh
        # had ended by then: a refresh since that reached no node ends the
        # retries (see NodesManager._error_instead_of_retry)
        last_error: Optional[Exception] = None
        last_refresh_at: Optional[float] = None

        # A MULTI_SHARD command whose keys span several slots is split once, as a slot is
        # fixed by its keys. Without a client-side cache the split is sent in one pipeline,
        # which retries the failed slots itself, so it is not retried here as well.
        splits = None
        if (
            not target_nodes_specified
            and command_policies.request_policy == RequestPolicy.MULTI_SHARD
        ):
            splits = self._split_multi_shard_command(*args)
            if (
                splits is not None
                and len(splits) > 1
                and self.nodes_manager._cache is None
            ):
                return self._execute_multi_shard_command(
                    command, splits, command_policies.response_policy, **kwargs
                )

        # The replies already got, kept across the attempts so a retry sends the command
        # only where it has not been answered: sending it again would run a write twice,
        # and change what a summed reply counts. Keyed by slot for a split MULTI_SHARD
        # command, by node name for a command sent to several nodes. Allocated only for
        # those: a command sent to one node is retried whole.
        replies: Optional[Dict[Any, Any]] = None

        for _ in range(execute_attempts):
            # Run a topology refresh an earlier error asked for, once due. The
            # flag is read inline: this runs before every attempt.
            if self.nodes_manager._refresh_requested:
                self.nodes_manager._run_requested_refresh(self.retry)
            if last_error is not None:
                outage_error = self.nodes_manager._error_instead_of_retry(
                    last_error, last_refresh_at
                )
                if outage_error is not None:
                    raise outage_error
            try:
                res = {}
                if not target_nodes_specified:
                    if splits is None:
                        # Only the first attempt reuses the slot. A retry computes it
                        # again, as a command without keys gets a new random slot on
                        # each attempt - also after an attempt that found no node for it
                        attempt_slot, slot = slot, None
                        # Determine the nodes to execute the command on
                        target_nodes = self._determine_nodes(
                            *args,
                            request_policy=command_policies.request_policy,
                            nodes_flag=passed_targets,
                            slot=attempt_slot,
                        )
                    elif len(splits) > 1:
                        if replies is None:
                            replies = {}
                        return self._execute_multi_shard_command_per_slot(
                            command,
                            splits,
                            command_policies.response_policy,
                            replies,
                            **kwargs,
                        )
                    else:
                        # One slot: sent as it is, to the node of the slot the split
                        # already computed
                        target_nodes = [self._get_node_from_slot(command, splits[0][0])]

                    if not target_nodes:
                        raise RedisClusterException(
                            "No targets were found to execute "
                            f"{truncate_text(command_text(args))} command on"
                        )
                    # Per attempt: only an attempt that failed on the default
                    # node replaces it
                    is_default_node = (
                        len(target_nodes) == 1
                        and target_nodes[0] == self.get_default_node()
                    )
                one_succeeded = (
                    command_policies.response_policy == ResponsePolicy.ONE_SUCCEEDED
                )
                fan_out = len(target_nodes) > 1
                if fan_out and replies is None:
                    replies = {}
                for node in target_nodes:
                    if fan_out and node.name in replies:
                        # Answered on an earlier attempt
                        res[node.name] = replies[node.name]
                        continue
                    try:
                        reply = self._execute_command(node, *args, **kwargs)
                    except RedisError as e:
                        # Every node is asked: the one that succeeds is not known up front.
                        # SCRIPT KILL succeeds only on the shard running the script.
                        if not one_succeeded:
                            raise
                        res[node.name] = e
                        continue
                    res[node.name] = reply
                    if fan_out:
                        replies[node.name] = reply

                if one_succeeded:
                    res, error = _split_successes_and_failure(
                        res, command_policies.response_policy
                    )
                    if error is not None:
                        raise error

                # Return the processed result
                # ``command``, not ``args[0]``: the result callbacks are keyed by the name
                # the policies were decided by, so a container command passed as two words
                # - ``execute_command("command", "count")`` - is dispatched as the command
                # that was actually routed. Telemetry deliberately does not follow; see the
                # note on the metric in the retry branch below.
                return self._process_result(
                    command,
                    res,
                    response_policy=command_policies.response_policy,
                    **kwargs,
                )
            except Exception as e:
                if retry_attempts > 0 and type(e) in self.__class__.ERRORS_ALLOW_RETRY:
                    if is_default_node:
                        # Replace the default cluster node
                        self.replace_default_node()
                    # The nodes and slots cache were reinitialized.
                    # Try again with the new cluster setup.
                    retry_attempts -= 1
                    failure_count += 1
                    last_error = e
                    last_refresh_at = self.nodes_manager._last_refresh_at

                    if hasattr(e, "connection"):
                        # ``args[0]``, not the resolved ``command``: every other metric in
                        # this class - including the per-command one ``_execute_command``
                        # records on success - names the command the caller spelled. Using
                        # the routed name only here would report one command under two
                        # names depending on whether it was retried.
                        self._record_command_metric(
                            command_name=args[0],
                            duration_seconds=time.monotonic() - start_time,
                            connection=e.connection,
                            error=e,
                        )

                        self._record_error_metric(
                            error=e,
                            connection=e.connection,
                            retry_attempts=failure_count,
                        )
                    # Space the attempts out as the retry backoff says; the
                    # refresh the error asked for runs after this delay
                    delay = self._retry_backoff_delay(self.retry, failure_count)
                    if delay > 0:
                        time.sleep(delay)
                    continue
                else:
                    # raise the exception
                    if hasattr(e, "connection"):
                        self._record_error_metric(
                            error=e,
                            connection=e.connection,
                            retry_attempts=failure_count,
                            is_internal=False,
                        )
                    raise _error_to_raise(
                        self.nodes_manager._last_refresh_unreachable_args, e
                    )

    def _himport_reconcile_discards(self, redis_node, connection):
        """Delegate to the shared sync HIMPORT executor."""
        return _himport_exec.reconcile_discards(redis_node, connection)

    def _himport_prepare_and_set(
        self,
        redis_node,
        connection,
        key,
        fieldset_name,
        values,
        fieldset,
        asking: bool = False,
    ):
        """Delegate to the shared sync HIMPORT executor."""
        return _himport_exec.prepare_and_set(
            redis_node,
            connection,
            key,
            fieldset_name,
            values,
            fieldset,
            asking=asking,
        )

    def _himport_execute_set(
        self,
        redis_node,
        connection,
        key,
        fieldset_name,
        values,
        asking: bool = False,
    ):
        """Delegate to the shared sync HIMPORT executor."""
        return _himport_exec.execute_set(
            redis_node, connection, key, fieldset_name, values, asking=asking
        )

    def _execute_command(self, target_node, *args, **kwargs):
        """
        Send a command to a node in the cluster
        """
        command = args[0]
        redis_node = None
        connection = None
        redirect_addr = None
        asking = False
        moved = False
        ttl = int(self.RedisClusterRequestTTL)

        # Start timing for observability
        start_time = time.monotonic()

        while ttl > 0:
            ttl -= 1
            # The previous attempt's connection was released by its finally and
            # may already belong to another caller. Forget it, so a failed
            # checkout below does not disconnect or release it a second time.
            connection = None
            try:
                if asking:
                    target_node = self.get_node(*redirect_addr)
                elif moved:
                    # MOVED occurred and the slots cache was updated,
                    # refresh the target node
                    slot = self.determine_slot(*args)
                    replica_safe = (
                        self.read_from_replicas
                        or self.load_balancing_strategy is not None
                    ) and self._is_replica_safe(command)
                    target_node = self.nodes_manager.get_node_from_slot(
                        slot,
                        replica_safe,
                        self.load_balancing_strategy if replica_safe else None,
                    )
                    moved = False

                redis_node = self.get_redis_connection(target_node)
                connection = get_connection(redis_node)
                himport_set = parse_himport_set_args(args)
                if asking and himport_set is None:
                    connection.send_command("ASKING")
                    redis_node.parse_response(connection, "ASKING", **kwargs)
                    asking = False
                if himport_set is not None:
                    # args == (HIMPORT_SET, key, fieldset_name, *values). A raw
                    # ``execute_command`` with too few args falls through to the
                    # normal send path below so the server returns its arity error
                    # instead of a client-side IndexError.
                    # The cluster
                    # executor lazily PREPAREs the fieldset on this connection and
                    # reconciles deferred DISCARDs, then SETs; it already applies the
                    # HIMPORT SET response callback, so it bypasses the cluster callback
                    # block below.
                    # This per-command branch in the hot dispatch path is deliberate
                    # and has no cleaner alternative: this is the only seam where the
                    # concrete routed connection is known, and connection-scoped
                    # session setup can only happen once that connection is chosen.
                    # On an ASK redirect ``asking`` is folded into the SET's own packed
                    # write (see the guard above that suppresses the standalone ASKING
                    # for HIMPORT SET) so the allowance sits immediately before the SET.
                    # Clear ``asking`` first and carry the allowance in a dedicated
                    # local: ``_himport_execute_set`` can raise a retriable MOVED/TRYAGAIN
                    # mid-exchange, and a stale ``asking`` would shadow the moved-retry
                    # branch on the next loop iteration (mirrors the async client).
                    key, fieldset_name, values = himport_set
                    ask_himport = asking
                    asking = False
                    response = self._himport_execute_set(
                        redis_node,
                        connection,
                        key,
                        fieldset_name,
                        values,
                        asking=ask_himport,
                    )
                    kwargs.pop("keys", None)
                else:
                    connection.send_command(*args, **kwargs)
                    response = redis_node.parse_response(connection, command, **kwargs)

                    # Remove keys entry, it needs only for cache.
                    kwargs.pop("keys", None)

                    if command in self.cluster_response_callbacks:
                        response = self.cluster_response_callbacks[command](
                            response, **kwargs
                        )

                self._record_command_metric(
                    command_name=command,
                    duration_seconds=time.monotonic() - start_time,
                    connection=connection,
                )
                return response
            except AuthenticationError as e:
                e.connection = connection if connection is not None else target_node
                self._record_command_metric(
                    command_name=command,
                    duration_seconds=time.monotonic() - start_time,
                    connection=e.connection,
                    error=e,
                )
                raise
            except MaxConnectionsError as e:
                # MaxConnectionsError indicates client-side resource exhaustion
                # (too many connections in the pool), not a node failure.
                # Don't treat this as a node failure - just re-raise the error
                # without reinitializing the cluster.
                # The connection in the error is used to report the metrics based on host and port info
                # so we use the target node object which contains the host and port info
                # because we did not get the connection yet
                e.connection = target_node
                self._record_command_metric(
                    command_name=command,
                    duration_seconds=time.monotonic() - start_time,
                    connection=e.connection,
                    error=e,
                )
                raise
            except MaxClientsReachedError as e:
                # The server refused a new connection because it is at its
                # maxclients limit: server-side capacity, not a node failure.
                # Recycling the node's working connections or refreshing the
                # topology would only open more connections the server refuses,
                # so re-raise without either. The connection that read the error
                # has already disconnected itself: read_response drops the
                # connection on any error it raises.
                e.connection = connection if connection is not None else target_node
                self._record_command_metric(
                    command_name=command,
                    duration_seconds=time.monotonic() - start_time,
                    connection=e.connection,
                    error=e,
                )
                raise
            except (ConnectionError, TimeoutError) as e:
                if is_debug_log_enabled():
                    connection_details = (
                        connection.extract_connection_details()
                        if connection
                        else "no connection"
                    )
                    # Log only the command name - argument values can carry
                    # secrets or user data.
                    args_log_str = safe_str(args[0])
                    logger.debug(
                        f"{type(e).__name__} received for command {args_log_str}, on node {target_node.name}, "
                        f"and connection: {connection}, {connection_details}, error: {e}"
                    )
                # this is used to report the metrics based on host and port info
                e.connection = connection if connection else target_node

                # ConnectionError can also be raised if we couldn't get a
                # connection from the pool before timing out, so check that
                # this is an actual connection before attempting to disconnect.
                if connection is not None:
                    connection.disconnect()
                # The node's other connections are kept: a timeout or a dropped
                # connection does not mean they are broken, and closing them all
                # would reconnect every caller of a node that may be healthy.
                # One the server closed is reconnected when it is checked out
                # (ConnectionPool.ensure_connection).

                # Move the failed node to the end of the cached nodes. This does
                # not set the order the refresh queries nodes in (it shuffles the
                # startup nodes and tries the failed one last through
                # last_failed_node_name below), and the refresh replaces the
                # nodes cache, so the new order only lasts until then.
                self.nodes_manager.move_node_to_end_of_cached_nodes(target_node.name)

                # DON'T set redis_connection = None - keep the pool for reuse
                # Ask for a topology refresh, run by the next attempt, of any
                # command, once due; provide the name of the failed node so we can
                # try it last
                self.nodes_manager._request_refresh(
                    last_failed_node_name=target_node.name
                )
                self._record_command_metric(
                    command_name=command,
                    duration_seconds=time.monotonic() - start_time,
                    connection=e.connection,
                    error=e,
                )
                raise e
            except MovedError as e:
                if is_debug_log_enabled():
                    connection_details = (
                        connection.extract_connection_details()
                        if connection
                        else "no connection"
                    )
                    # Log only the command name - argument values can carry
                    # secrets or user data.
                    args_log_str = safe_str(args[0])
                    logger.debug(
                        f"MOVED error received for command {args_log_str}, on node {target_node.name}, "
                        f"and connection: {connection}, {connection_details}, error: {e}"
                    )
                _fill_missing_redirect_host(e, target_node.host)
                # Patch the slots/nodes cache with the redirected node and try
                # again. Every 'reinitialize_steps' MOVED errors, also ask for a
                # refresh of the whole topology, run by the next attempt of any
                # command once due: the redirect needs only this slot, which the
                # patch already points to the node that owns it.
                # 'reinitialize_steps' counter will increase faster when
                # the same client object is shared between multiple threads. To
                # reduce the frequency you can set this variable in the
                # RedisCluster constructor.
                self.reinitialize_counter += 1
                self.nodes_manager.move_slot(e)
                if _should_request_refresh(
                    self.reinitialize_steps, self.reinitialize_counter
                ):
                    # The refresh also queries the node the error pointed to
                    self.nodes_manager._request_refresh(
                        additional_startup_nodes_info=[
                            self.nodes_manager.remap_host_port(e.host, e.port)
                        ]
                    )
                    # Reset the counter
                    self.reinitialize_counter = 0
                moved = True
                self._record_command_metric(
                    command_name=command,
                    duration_seconds=time.monotonic() - start_time,
                    connection=connection,
                    error=e,
                )
                self._record_error_metric(
                    error=e,
                    connection=connection,
                )
            except TryAgainError as e:
                if is_debug_log_enabled():
                    connection_details = (
                        connection.extract_connection_details()
                        if connection
                        else "no connection"
                    )
                    # Log only the command name - argument values can carry
                    # secrets or user data.
                    args_log_str = safe_str(args[0])
                    logger.debug(
                        f"TRYAGAIN error received for command {args_log_str}, on node {target_node.name}, "
                        f"and connection: {connection}, {connection_details}"
                    )
                if ttl < self.RedisClusterRequestTTL / 2:
                    time.sleep(0.05)

                self._record_command_metric(
                    command_name=command,
                    duration_seconds=time.monotonic() - start_time,
                    connection=connection,
                    error=e,
                )
                self._record_error_metric(
                    error=e,
                    connection=connection,
                )
            except AskError as e:
                if is_debug_log_enabled():
                    connection_details = (
                        connection.extract_connection_details()
                        if connection
                        else "no connection"
                    )
                    # Log only the command name - argument values can carry
                    # secrets or user data.
                    args_log_str = safe_str(args[0])
                    logger.debug(
                        f"ASK error received for command {args_log_str}, on node {target_node.name}, "
                        f"and connection: {connection}, {connection_details}, error: {e}"
                    )
                _fill_missing_redirect_host(e, target_node.host)
                redirect_addr = self.nodes_manager.remap_host_port(e.host, e.port)
                asking = True

                self._record_command_metric(
                    command_name=command,
                    duration_seconds=time.monotonic() - start_time,
                    connection=connection,
                    error=e,
                )
                self._record_error_metric(
                    error=e,
                    connection=connection,
                )
            except (ClusterDownError, SlotNotCoveredError) as e:
                # ClusterDownError can occur during a failover and to get
                # self-healed, we will try to reinitialize the cluster layout
                # and retry executing the command

                # SlotNotCoveredError can occur when the cluster is not fully
                # initialized or can be temporary issue.
                # We will try to reinitialize the cluster topology
                # and retry executing the command

                time.sleep(0.25)
                # Refreshed here, not paced or asked for: this command raises the
                # refresh error if it fails
                self.nodes_manager.initialize()

                # if we have a connection, use it, otherwise use the target node
                # object which contains the host and port info
                # this is used to report the metrics based on host and port info
                e.connection = connection if connection else target_node
                self._record_command_metric(
                    command_name=command,
                    duration_seconds=time.monotonic() - start_time,
                    connection=e.connection,
                    error=e,
                )
                raise
            except ResponseError as e:
                # this is used to report the metrics based on host and port info
                # ResponseError typically happens after get_connection() succeeds,
                # so connection should be available
                e.connection = connection if connection else target_node
                self._record_command_metric(
                    command_name=command,
                    duration_seconds=time.monotonic() - start_time,
                    connection=e.connection,
                    error=e,
                )
                raise
            except Exception as e:
                if connection:
                    connection.disconnect()

                # if we have a connection, use it, otherwise use the target node
                # object which contains the host and port info
                # this is used to report the metrics based on host and port info
                e.connection = connection if connection else target_node
                self._record_command_metric(
                    command_name=command,
                    duration_seconds=time.monotonic() - start_time,
                    connection=e.connection,
                    error=e,
                )
                raise e
            finally:
                if connection is not None:
                    redis_node.connection_pool.release(connection)

        e = ClusterError("TTL exhausted.")
        # In this case we should have an active connection.
        # If we are here, we have received many MOVED or ASK errors and finally exhausted the TTL.
        # This means that we used an active connection to read from the socket.
        # This is used to report metrics based on the host and port information.
        e.connection = connection
        self._record_command_metric(
            command_name=command,
            duration_seconds=time.monotonic() - start_time,
            connection=connection,
            error=e,
        )
        raise e

    def _record_command_metric(
        self,
        command_name: str,
        duration_seconds: float,
        connection: Connection,
        error=None,
    ):
        """
        Records operation duration metric directly.
        """
        host = connection.host if connection else "unknown"
        port = connection.port if connection else 0
        db = str(connection.db) if connection and hasattr(connection, "db") else "0"

        record_operation_duration(
            command_name=command_name,
            duration_seconds=duration_seconds,
            server_address=host,
            server_port=port,
            db_namespace=db,
            error=error,
        )

    def _record_error_metric(
        self,
        error: Exception,
        connection: Union[Connection, "ClusterNode"],
        is_internal: bool = True,
        retry_attempts: Optional[int] = None,
    ):
        """
        Records error count metric directly.
        Accepts either a Connection or ClusterNode object.
        """
        record_error_count(
            server_address=connection.host,
            server_port=connection.port,
            network_peer_address=connection.host,
            network_peer_port=connection.port,
            error_type=error,
            retry_attempts=retry_attempts if retry_attempts is not None else 0,
            is_internal=is_internal,
        )

    def close(self) -> None:
        try:
            with self._lock:
                if self.nodes_manager:
                    self.nodes_manager.close()
        except AttributeError:
            # RedisCluster's __init__ can fail before nodes_manager is set
            pass

    def _process_result(self, command, res, response_policy: ResponsePolicy, **kwargs):
        """
        Process the result of the executed command.
        The function would return a dict or a single value.

        :type command: str
        :type res: dict

        `res` should be in the following format:
            Dict<node_name, command_result>

        A command's own result callback merges the replies when it has one. Otherwise a
        single reply is returned as it is, and the replies of several nodes are folded by
        the command's response policy.
        """
        if command in self.result_callbacks:
            return self.result_callbacks[command](command, res, **kwargs)
        elif len(res) == 1:
            # When we execute the command on a single node, we can
            # remove the dictionary and return a single response
            return list(res.values())[0]
        elif response_policy == ResponsePolicy.SPECIAL:
            special = _SPECIAL_RESPONSE_CALLBACKS.get(command)
            if special is not None:
                return special(res)

        return _RESPONSE_POLICY_CALLBACKS[response_policy](res)

    def load_external_module(self, funcname, func):
        """
        This function can be used to add externally defined redis modules,
        and their namespaces to the redis client.

        ``funcname`` - A string containing the name of the function to create
        ``func`` - The function, being added to this class.
        """
        setattr(self, funcname, func)

    def transaction(self, func, *watches, **kwargs):
        """
        Convenience method for executing the callable `func` as a transaction
        while watching all keys specified in `watches`. The 'func' callable
        should expect a single argument which is a Pipeline object.
        """
        shard_hint = kwargs.pop("shard_hint", None)
        value_from_callable = kwargs.pop("value_from_callable", False)
        watch_delay = kwargs.pop("watch_delay", None)
        with self.pipeline(True, shard_hint) as pipe:
            while True:
                try:
                    if watches:
                        pipe.watch(*watches)
                    func_value = func(pipe)
                    exec_value = pipe.execute()
                    return func_value if value_from_callable else exec_value
                except WatchError:
                    if watch_delay is not None and watch_delay > 0:
                        time.sleep(watch_delay)
                    continue


class ClusterNode:
    def __init__(self, host, port, server_type=None, redis_connection=None):
        if host == "localhost":
            host = _resolve_localhost()

        self.host = host
        self.port = port
        self.name = get_node_name(host, port)
        self.server_type = server_type
        self.redis_connection = redis_connection

    def __repr__(self):
        return (
            f"[host={self.host},"
            f"port={self.port},"
            f"name={self.name},"
            f"server_type={self.server_type},"
            f"redis_connection={self.redis_connection}]"
        )

    def __eq__(self, obj):
        return isinstance(obj, ClusterNode) and obj.name == self.name

    def __hash__(self):
        return hash(self.name)


class LoadBalancingStrategy(Enum):
    ROUND_ROBIN = "round_robin"
    ROUND_ROBIN_REPLICAS = "round_robin_replicas"
    RANDOM = "random"
    RANDOM_REPLICA = "random_replica"


# The strategies that exclude the primary. ``LoadBalancer`` derives the same thing per
# strategy as the ``replicas_only`` bit it passes to its index helpers below, but it can
# only express it as an index into one shard's node list. Named here so the keyless
# routing path - which has no shard, and so no list to index - can ask the same question.
# A strategy added to the enum has to be classified here too.
_REPLICAS_ONLY_STRATEGIES = frozenset(
    {
        LoadBalancingStrategy.ROUND_ROBIN_REPLICAS,
        LoadBalancingStrategy.RANDOM_REPLICA,
    }
)


class LoadBalancer:
    """
    Round-Robin Load Balancing
    """

    def __init__(self, start_index: int = 0) -> None:
        self.primary_to_idx: dict[str, int] = {}
        self.start_index: int = start_index
        self._lock: threading.Lock = threading.Lock()

    def get_server_index(
        self,
        primary: str,
        list_size: int,
        load_balancing_strategy: LoadBalancingStrategy = LoadBalancingStrategy.ROUND_ROBIN,
    ) -> int:
        if load_balancing_strategy == LoadBalancingStrategy.RANDOM_REPLICA:
            return self._get_random_server_index(
                list_size,
                replicas_only=True,
            )
        elif load_balancing_strategy == LoadBalancingStrategy.RANDOM:
            return self._get_random_server_index(
                list_size,
                replicas_only=False,
            )
        else:
            return self._get_round_robin_index(
                primary,
                list_size,
                load_balancing_strategy == LoadBalancingStrategy.ROUND_ROBIN_REPLICAS,
            )

    def reset(self) -> None:
        with self._lock:
            self.primary_to_idx.clear()

    def _get_random_server_index(self, list_size: int, replicas_only: bool) -> int:
        return random.randint(1 if replicas_only else 0, list_size - 1)

    def _get_round_robin_index(
        self, primary: str, list_size: int, replicas_only: bool
    ) -> int:
        with self._lock:
            server_index = self.primary_to_idx.setdefault(primary, self.start_index)
            if replicas_only and server_index == 0:
                # skip the primary node index
                server_index = 1
            # Update the index for the next round
            self.primary_to_idx[primary] = (server_index + 1) % list_size
            return server_index


class NodesManager:
    def __init__(
        self,
        startup_nodes: list[ClusterNode],
        from_url=False,
        require_full_coverage=False,
        lock: "threading.RLock | None" = None,
        dynamic_startup_nodes=True,
        connection_pool_class=ConnectionPool,
        address_remap: Callable[[Tuple[str, int]], Tuple[str, int]] | None = None,
        cache: CacheInterface | None = None,
        cache_config: CacheConfig | None = None,
        cache_factory: CacheFactoryInterface | None = None,
        event_dispatcher: EventDispatcher | None = None,
        maint_notifications_config: MaintNotificationsConfig | None = None,
        himport_registry: HImportRegistry | None = None,
        metadata_resolver: MetadataResolver | None = None,
        topology_refresh_min_interval: float | None = None,
        **kwargs,
    ):
        # Shared, cluster-wide HIMPORT registry object, injected onto every node's pool
        # in create_redis_node (not forwarded through connection_kwargs, so all nodes
        # reuse the one object rather than rebuilding it per node).
        self.himport_registry = himport_registry
        self.nodes_cache: dict[str, ClusterNode] = {}
        self.slots_cache: dict[int, list[ClusterNode]] = {}
        self.startup_nodes: dict[str, ClusterNode] = {n.name: n for n in startup_nodes}
        self.default_node: Optional[ClusterNode] = None
        self._epoch: int = 0
        self.from_url = from_url
        self._require_full_coverage = require_full_coverage
        self._dynamic_startup_nodes = dynamic_startup_nodes
        self.connection_pool_class = connection_pool_class
        self.address_remap = address_remap
        # Shared, cluster-wide metadata resolver, injected onto every node's client in
        # create_redis_node for the same reason the cache and the HIMPORT registry are:
        # every node must resolve command metadata - and therefore cache eligibility -
        # through the one object the cluster client was configured with.
        self._metadata_resolver = metadata_resolver
        # The minimum interval between error-triggered refreshes, or None for
        # _TOPOLOGY_REFRESH_MIN_INTERVAL_SECONDS. See _refresh_due.
        self._topology_refresh_min_interval = topology_refresh_min_interval

        self._cache: Optional[CacheInterface] = None
        if cache:
            self._cache = cache
        elif cache_factory is not None:
            self._cache = cache_factory.get_cache()
        elif cache_config is not None:
            # Injected here, on a copy, rather than left to the node pools: the cluster hands
            # every node the one cache built below, so each pool sees a ``cache=`` and would
            # set the resolver on the configuration inside it - which is the caller's object,
            # since ``CacheFactory`` holds it by reference. Copying keeps a ``CacheConfig``
            # reused across clients from picking up whichever resolver was injected last,
            # exactly as ``ConnectionPool.__init__`` does for the standalone client.
            #
            # Only this branch needs it. ``cache=`` and ``cache_factory=`` hand over a whole
            # cache whose configuration the caller owns, and the node pools set the resolver
            # on it in place - the same thing they do for a standalone client given one.
            if metadata_resolver is not None and isinstance(cache_config, CacheConfig):
                cache_config = copy(cache_config)
                cache_config.set_metadata_resolver(metadata_resolver)

            self._cache = CacheFactory(cache_config).get_cache()
        self.connection_kwargs = kwargs
        self.read_load_balancer = LoadBalancer()

        # nodes_cache / slots_cache / startup_nodes / default_node are protected by _lock
        if lock is None:
            self._lock = threading.RLock()
        else:
            self._lock = lock

        # initialize holds _initialization_lock to dedup multiple calls to reinitialize;
        # note that if we hold both _lock and _initialization_lock, we _must_ acquire
        # _initialization_lock first (ie: to have a consistent order) to avoid deadlock.
        #
        # The same ordering rule extends to OSSMaintNotificationsHandler._lock, which
        # is a third lock in this graph: initialize runs a CLUSTER SLOTS round trip
        # while holding _initialization_lock, and the response can carry an SMIGRATED
        # push that is handled inline on that thread and needs the handler's _lock. The
        # full order is therefore
        #     _initialization_lock -> OSSMaintNotificationsHandler._lock
        #         -> NodesManager._lock / connection pool locks
        # ie: a thread holding the handler's _lock must never wait for
        # _initialization_lock.
        self._initialization_lock: threading.RLock = threading.RLock()
        # Ident of the thread currently running initialize, or None. Written only
        # under _initialization_lock; see the re-entrancy guard in initialize.
        self._initializing_thread_id: Optional[int] = None
        # When the last refresh ended, how many failed in a row, and when the
        # next error-triggered refresh is due. Every refresh that ends clears
        # the due time and the next check computes it, once, from the backoff
        # of the caller's retry (a jittered backoff returns a new value on
        # every call). See _refresh_due.
        self._last_refresh_at: Optional[float] = None
        self._failed_refreshes = 0
        self._refresh_due_at: Optional[float] = None
        # The message (args) of the error of the last refresh if it reached no
        # node, cleared by a refresh that ends otherwise; only the message, so
        # the error does not keep the frames of that refresh alive. See
        # _error_to_raise.
        self._last_refresh_unreachable_args: Optional[Tuple[Any, ...]] = None
        # A refresh requested by an error path and not run yet; the next
        # command runs it once it is due. All written under _lock.
        self._refresh_requested = False
        self._refresh_requested_at_epoch = 0
        self._requested_additional_startup_nodes: List[Tuple[str, int]] = []
        self._requested_last_failed_node_name: Optional[str] = None
        self._requested_disconnect_startup_nodes_pools = True

        if event_dispatcher is None:
            self._event_dispatcher = EventDispatcher()
        else:
            self._event_dispatcher = event_dispatcher
        self._credential_provider = self.connection_kwargs.get(
            "credential_provider", None
        )
        self.maint_notifications_config = maint_notifications_config

        self.initialize()

    def get_node(
        self,
        host: Optional[str] = None,
        port: Optional[int] = None,
        node_name: Optional[str] = None,
    ) -> Optional[ClusterNode]:
        """
        Get the requested node from the cluster's nodes.
        nodes.
        :return: ClusterNode if the node exists, else None
        """
        if host and port:
            # the user passed host and port
            if host == "localhost":
                host = _resolve_localhost()
            with self._lock:
                return self.nodes_cache.get(get_node_name(host=host, port=port))
        elif node_name:
            with self._lock:
                return self.nodes_cache.get(node_name)
        else:
            return None

    def move_slot(self, e: Union[AskError, MovedError]):
        """
        Update the slot's node with the redirected one
        """
        node_changed = False
        # The redirect carries the address the node advertises, like
        # CLUSTER SLOTS does, so it needs the same remapping to be reachable
        host, port = self.remap_host_port(e.host, e.port)
        with self._lock:
            redirected_node = self.get_node(host=host, port=port)
            if redirected_node is not None:
                # The node already exists
                if redirected_node.server_type is not PRIMARY:
                    # Update the node's server type
                    redirected_node.server_type = PRIMARY
            else:
                # This is a new node, we will add it to the nodes cache
                redirected_node = ClusterNode(host, port, PRIMARY)
                self.nodes_cache[redirected_node.name] = redirected_node

            slot_nodes = self.slots_cache[e.slot_id]
            if redirected_node not in slot_nodes:
                # The new slot owner is a new server, or a server from a different
                # shard. We need to remove all current nodes from the slot's list
                # (including replications) and add just the new node.
                self.slots_cache[e.slot_id] = [redirected_node]
                node_changed = True
            elif redirected_node is not slot_nodes[0]:
                # The MOVED error resulted from a failover, and the new slot owner
                # had previously been a replica.
                old_primary = slot_nodes[0]
                # Update the old primary to be a replica and add it to the end of
                # the slot's node list
                old_primary.server_type = REPLICA
                slot_nodes.append(old_primary)
                # Remove the old replica, which is now a primary, from the slot's
                # node list
                slot_nodes.remove(redirected_node)
                # Override the old primary with the new one
                slot_nodes[0] = redirected_node
                if self.default_node == old_primary:
                    # Update the default node with the new primary
                    self.default_node = redirected_node
                node_changed = True
            # else: circular MOVED to current primary -> no-op
        # Dispatch outside the lock so listeners can acquire their own locks
        # without risk of deadlock. Skipped on the no-op branch to avoid
        # needless reconciliation walks under MOVED storms. A listener must
        # not break slots-cache refresh; log and continue so a single buggy
        # listener cannot starve the rest.
        if node_changed:
            try:
                self._event_dispatcher.dispatch(AfterSlotsCacheRefreshEvent())
            except Exception as exc:
                # Don't shadow the method parameter ``e``: ``except as`` binds
                # the listener exception in the function scope and ``del``s
                # the name on block exit (PEP 3134), which would also wipe
                # out the original AskError/MovedError parameter.
                logger.exception(
                    "listener raised during slots-cache refresh: %s: %s",
                    type(exc).__name__,
                    exc,
                )

    @deprecated_args(
        args_to_warn=["server_type"],
        reason=(
            "In case you need select some load balancing strategy "
            "that will use replicas, please set it through 'load_balancing_strategy'"
        ),
        version="5.3.0",
    )
    def get_node_from_slot(
        self,
        slot: int,
        read_from_replicas: bool = False,
        load_balancing_strategy: Optional[LoadBalancingStrategy] = None,
        server_type: Optional[Literal["primary", "replica"]] = None,
    ) -> ClusterNode:
        """
        Gets a node that servers this hash slot
        """

        if read_from_replicas is True and load_balancing_strategy is None:
            load_balancing_strategy = LoadBalancingStrategy.ROUND_ROBIN

        with self._lock:
            if self.slots_cache.get(slot) is None or len(self.slots_cache[slot]) == 0:
                raise SlotNotCoveredError(
                    f'Slot "{slot}" not covered by the cluster. '
                    + f'"require_full_coverage={self._require_full_coverage}"'
                )

            if len(self.slots_cache[slot]) > 1 and load_balancing_strategy:
                # get the server index using the strategy defined in load_balancing_strategy
                primary_name = self.slots_cache[slot][0].name
                node_idx = self.read_load_balancer.get_server_index(
                    primary_name, len(self.slots_cache[slot]), load_balancing_strategy
                )
            elif (
                server_type is None
                or server_type == PRIMARY
                or len(self.slots_cache[slot]) == 1
            ):
                # return a primary
                node_idx = 0
            else:
                # return a replica
                # randomly choose one of the replicas
                node_idx = random.randint(1, len(self.slots_cache[slot]) - 1)

            return self.slots_cache[slot][node_idx]

    def get_nodes_by_server_type(self, server_type: Literal["primary", "replica"]):
        """
        Get all nodes with the specified server type
        :param server_type: 'primary' or 'replica'
        :return: list of ClusterNode
        """
        with self._lock:
            return [
                node
                for node in self.nodes_cache.values()
                if node.server_type == server_type
            ]

    @deprecated_function(
        reason="This method is not used anymore internally. The startup nodes are populated automatically.",
        version="7.0.2",
    )
    def populate_startup_nodes(self, nodes):
        """
        Populate all startup nodes and filters out any duplicates
        """
        with self._lock:
            for n in nodes:
                self.startup_nodes[n.name] = n

    def move_node_to_end_of_cached_nodes(self, node_name: str) -> None:
        """
        Move a failing node to the end of startup_nodes and nodes_cache so it's
        tried last during reinitialization and when selecting the default node.
        If the node is not in the respective list, nothing is done.

        Runs under the lock: the error paths of many threads call it at once
        when a node fails, and with dynamic startup nodes both names point to
        the same dict.
        """
        with self._lock:
            # Move in startup_nodes
            if node_name in self.startup_nodes and len(self.startup_nodes) > 1:
                node = self.startup_nodes.pop(node_name)
                self.startup_nodes[node_name] = node  # Re-insert at end

            # Move in nodes_cache - this affects get_nodes_by_server_type
            # ordering which is used to select the default_node during
            # initialize()
            if node_name in self.nodes_cache and len(self.nodes_cache) > 1:
                node = self.nodes_cache.pop(node_name)
                self.nodes_cache[node_name] = node  # Re-insert at end

    def check_slots_coverage(self, slots_cache):
        # Validate if all slots are covered or if we should try next
        # startup node
        for i in range(0, REDIS_CLUSTER_HASH_SLOTS):
            if i not in slots_cache:
                return False
        return True

    def create_redis_connections(self, nodes):
        """
        This function will create a redis connection to all nodes in :nodes:
        """
        nodes = list(nodes)
        self._create_redis_connections(nodes)
        with self._lock:
            current_nodes = list(self.nodes_cache.values())
        self._dispatch_pools_instantiated(chain(current_nodes, nodes))

    def _create_redis_connections(self, nodes) -> None:
        """
        Create a redis connection for every node in :nodes: that has none,
        without registering them for re-authentication.
        """
        for node in nodes:
            if node.redis_connection is None:
                node.redis_connection = self.create_redis_node(
                    host=node.host,
                    port=node.port,
                    maint_notifications_config=self.maint_notifications_config,
                    **self.connection_kwargs,
                )

    def _dispatch_pools_instantiated(self, nodes) -> None:
        """
        Register the connection pools of :nodes: for re-authentication.

        A streaming credential provider keeps only the last callback registered,
        so the event must list the pool of every node that is still serving the
        cluster, not just the pools created last.
        """
        connection_pools = []
        seen = set()
        for node in nodes:
            if node.redis_connection is None:
                continue
            pool = node.redis_connection.connection_pool
            if id(pool) not in seen:
                seen.add(id(pool))
                connection_pools.append(pool)

        self._event_dispatcher.dispatch(
            AfterPooledConnectionsInstantiationEvent(
                connection_pools, ClientType.SYNC, self._credential_provider
            )
        )

    @staticmethod
    def _free_pool_connections(pool) -> None:
        """
        Mark the in-use connections of :pool: for reconnect, so they are
        closed once their current command completes, and disconnect its free
        connections.
        """
        with pool._lock:
            pool.update_active_connections_for_reconnect()
            pool.disconnect_free_connections()

    def _release_removed_nodes(self, old_nodes_cache, new_node_names) -> None:
        """
        Release the connections of the nodes that left the topology.

        Nodes that stay keep their connections whatever their role: the server
        keeps the session state of a connection across a role change, READONLY
        is sent on every connection when reads from replicas are enabled, and a
        command that reaches a node that no longer serves its slot gets MOVED.

        :new_node_names: are the names of the new topology taken when it was
        published, under the lock: the published cache itself can be halfway
        through a move_node_to_end_of_cached_nodes on another thread.
        """
        for name, node in old_nodes_cache.items():
            if name not in new_node_names and node.redis_connection is not None:
                if is_debug_log_enabled():
                    logger.debug(
                        f"Topology refresh: releasing connections of removed node {name}"
                    )
                self._free_pool_connections(node.redis_connection.connection_pool)

    def create_redis_node(
        self,
        host,
        port,
        **kwargs,
    ):
        # We are configuring the connection pool not to retry
        # connections on lower level clients to avoid retrying
        # connections to nodes that are not reachable
        # and to avoid blocking the connection pool.
        # The only error that will have some handling in the lower
        # level clients is ConnectionError which will trigger disconnection
        # of the socket.
        # The retries will be handled on cluster client level
        # where we will have proper handling of the cluster topology
        node_retry_config = Retry(
            backoff=NoBackoff(), retries=0, supported_errors=(ConnectionError,)
        )

        connection_pool = kwargs.pop("connection_pool", None)
        if connection_pool is not None:
            r = Redis(connection_pool=connection_pool)
        else:
            # parse_url already turns rediss:// into SSLConnection, do the same
            # for ssl=True
            if not self.from_url and kwargs.pop("ssl", False)