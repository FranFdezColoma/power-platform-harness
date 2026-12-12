# Dataverse Schema Standards

## Extend before you create

- Do not create a custom table when a standard table already models the concept.
- Inspect the real metadata with `dv-metadata` before deciding. Never assume a standard table does or does not already have the column you need.

## Table ownership

- Always create custom tables with `User or team` ownership (`OwnershipType = UserOwned`).

## Naming

- Schema names are PascalCase with the publisher prefix: `{{publisher_prefix}}_WorkOrderCategory`.
- Always end custom lookup column schema names with `Id` and their logical names with `id` (for example, `{{publisher_prefix}}_CustomerId` and `{{publisher_prefix}}_customerid`).
- Display names are in the environment's base language; other languages ship as translations. Never hardcode a translated label.
- Name the concept, not the type: `{{publisher_prefix}}_ApprovalDate`, not `{{publisher_prefix}}_Date2`.

## Columns

- Choose the type deliberately and once. Changing the type of a populated column in Dataverse means delete and recreate, with data loss.
- Choice for closed, stable sets the code knows about. Lookup for data the business maintains. Never free text for a state or a category.
- Never model status with a custom text or number column. Use the state/status pair, or a choice.
- Date columns MUST have their behaviour decided explicitly: `User Local` for moments in time, `Date Only` for calendar dates, `Time-Zone Independent` for dates that must not shift. Accepting the default here is what makes a service date move by a day for a technician in another time zone.
- Set precision on decimal and currency columns to what the business requires, not to the default.
- Required, recommended and optional are business decisions, not defaults. A required column that existing data cannot satisfy blocks every future save on that table.
- Set a maximum length that reflects the data instead of leaving every text column at 100.

## Relationships

- Default cascade behaviour is `Referential, Restrict Delete`: it prevents orphans without cascading destructive operations.
- `Parental` only when the child genuinely cannot exist without the parent and must inherit its security.
- Never take `Cascade All` as a default. Each cascaded operation multiplies write cost and can exceed platform limits on a large parent.
- A many-to-many relationship needs justification; an intersect table with its own columns is usually the right answer, because the relationship almost always turns out to carry data.
- Name relationships for the role they express, not `{{publisher_prefix}}_account_case_1`.

## Keys, auditing & data

- Every table that receives data from an external system MUST have an alternate key covering the external identifier, so integrations upsert instead of duplicating.
- Enable auditing per table and per column where it is actually needed. Enabling it globally is a storage and performance cost with no owner.
