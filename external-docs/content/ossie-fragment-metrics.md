# Fragment Metrics in Ossie

A fragment metric is a metric COA builds from parts: a member key, conditions with parameters and presets,
dimensions and measures (see [Metrics](metrics.md)). An Ossie export with `fragmentMetrics=true`
(`GET /namespaces/{namespaceId}/export-metrics?documentFormat=ossie&fragmentMetrics=true`) writes each fragment metric your grant lets you
read as a native Ossie metric, and an Ossie import (`POST /namespaces/{namespaceId}/import-metrics` with `documentFormat: "ossie"`) rebuilds it, under
the same name.

Without `fragmentMetrics=true` (or with `fragmentMetrics=false`), the export leaves fragment metrics out: each is a
loss with reason `fragment_metric`, and a plain Ossie reader of the file finds no fragment metric at all. With
`fragmentMetrics=true` it finds each one as a native metric counting its members (see below).

**Rolling back.** An earlier release has no Ossie import, so it imports no Ossie file, with or without fragment
metrics (see [Rolling back to an earlier release](deploying.md#rolling-back-to-an-earlier-release)).

## What a plain Ossie reader sees

The native metric is valid Ossie on its own. Its expression is the metric's member count, with no condition
applied:

```json
{
  "name": "paid_with",
  "description": "Customers who paid with a payment type",
  "expression": {
    "dialects": [{"dialect": "ANSI_SQL", "expression": "COUNT(DISTINCT customers.customer_unique_id)"}]
  },
  "custom_extensions": [{"vendor_name": "COA", "data": "{\"fragmentMetric\": \"...\"}"}]
}
```

The count uses the dataset for the fragment's source and table (`customers` here). On a governed dataset it
reuses the field that reads the member column, even when the field has another name. Unquoted column names
match regardless of case. Export double-quotes reserved names in their stored spelling. On Snowflake, for example,
`"rank"` and `"RANK"` identify different columns. If no field reads the column, export declares one for the count. When its name is
already taken, `fragment_member_field_conflict` in the loss report names the new field. For example, if the
field `order_id` reads `oid` and the fragment counts the physical column `order_id`, the count uses
`orders.order_id_2`. Re-import restores the complete fragment and the original governed fields.

A field that export declares only for the count on a keyed dataset carries the COA extension
`"fragmentMemberOnly": true`. Re-import drops those fields (the governed dataset keeps its own); it refuses the
file with a schema error if the marker is anything other than `true` or if that extension also carries other COA
keys. Another tool should leave the marker alone.

When no exported dataset reads that source and table, export declares each counted member column on a keyless
dataset and reports `synthesized_dataset`. The dataset takes the table's last name, then the qualified table
name if needed (`other.orders`), with a suffix if that also collides (`other.orders_2`). A tool that ignores
COA's extension sees an unconditioned count of members. The parameters and conditions live in the COA entry.

## The COA entry: `fragmentMetric`

The metric's COA entry (`vendor_name: COA`) holds one member, `fragmentMetric`: the metric's record, as one JSON text.
The record has the same form as a record of a metric-record file (`format: coa-metric-records`, see
[Metrics](metrics.md)). Numbers inside it travel exactly, which a JSON number in the entry itself would not do.
For `paid_with`, the text holds:

```json
{
  "name": "paid_with",
  "description": "Customers who paid with a payment type",
  "dataSourceId": "ds-1",
  "sourceTable": "customers",
  "fragment": {
    "memberKey": "c.customer_unique_id",
    "joins": [
      {"table": "orders", "alias": "o", "on": [{"left": "o.customer_id", "right": "c.customer_id"}],
       "relationship": "ONE_TO_MANY"}
    ],
    "filters": [{"column": "o.payment_type", "op": "EQ", "param": "payment_type"}],
    "parameters": [{"name": "payment_type", "type": "ENTITY", "entityClass": "payment_type"}],
    "dimensions": {"state": "c.customer_state"},
    "subject": ["customers"]
  }
}
```

- `fragment` is the whole fragment: every parameter, preset, condition, dimension and measure. The record must have
  one, and only the members listed here; any other member refuses the import.
- `dataSourceId` and `sourceTable` are the source and the table the fragment reads.
- An export writes no `expression` for a fragment metric. A record that carries one (written by an earlier release)
  is checked as CreateMetric checks an expression beside a fragment (its dialect must be one of the list, and its
  shape an expression's), then ignored, because the fragment defines the metric.
- The other members a record can hold (`aiContext`, `unit`, `returnType`, `defaultTimeGrain`,
  `ontologyConcepts`) are carried when the metric has them.

## Importing

An Ossie import rebuilds each `fragmentMetric` record under its metric's name, with every check CreateMetric makes.
Its source must be registered and approved in the target namespace, and the table must exist there. Into another
namespace, the record's `dataSourceId` is mapped by source name, as the datasets' are (see the file's `sources`);
a source the target does not hold refuses the file before anything is written. The name must not be taken: a
name a raw SQL metric holds is refused `already_exists`, one a metric of another kind holds `duplicate_name`, also
when your grant hides that metric.

The whole file imports, or nothing does: if one record is refused, no object of the file is written, and the answer
names the metric (`metric:paid_with: ...`). With `acceptLosses: true`, a refused record is left out instead, as a
loss with reason `metric_not_stored` and its refusal as the message, and the rest of the file imports. A record an
earlier release stored can be refused today, for example one with a `TIME_WINDOW` parameter.

The importer becomes the metric's `definedBy`, and `effectiveFrom` is the day of the import.
