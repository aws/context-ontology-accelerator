# COA-Native Files

A COA-native file holds a namespace's graph definitions exactly as COA stores them: the datasets on graph (SPARQL)
sources, the entities on them, their relationships, and the segments and metrics built on them. Use it to back up
those definitions, or to copy them into another namespace or another COA environment. Each definition keeps its id
and comes back unchanged.

The import and export routes are part of metric interchange (see
[Deploying](deploying.md#governed-metrics-api-and-metric-interchange)). The graph metric editor also reads a stored
graph metric through the export.

SQL definitions are not in a COA-native file: export and import them as Ossie (`ExportMetrics` with `documentFormat=ossie`, `ImportMetrics` with `documentFormat: "ossie"`),
fragment metrics included (see [Fragment Metrics in Ossie](ossie-fragment-metrics.md)). The
metrics you create with `CreateMetric` move as a metric-record file (see [Metrics](metrics.md)).

## What the file looks like

```json
{
  "format": "coa-native-governed-model",
  "schema": "urn:coa:schema:governed-model:1",
  "formatVersion": 1,
  "name": "a1b2c3d4-e5f6-4a7b-8c9d-0e1f2a3b4c5d",
  "documents": [
    {
      "kind": "dataset",
      "key": "households",
      "document": {
        "name": "households",
        "source": {"dataSourceId": "affinity_graph", "graphClass": "https://example.test/affinity/schema/Household"},
        "primaryKey": ["household"],
        "fields": [
          {"name": "household", "datatype": "iri"},
          {"name": "dma", "datatype": "string", "dimension": true,
           "expr": {"predicate": "https://example.test/affinity/schema/dma"}}
        ]
      }
    }
  ],
  "loss": [],
  "sources": [{"dataSourceId": "affinity_graph", "name": "affinity_graph", "sourceSubType": "RDF_SPARQL"}]
}
```

- `name` is the id of the namespace the file was exported from.
- `documents` lists each definition with its `kind` (`dataset`, `relationship`, `entity`, `segment` or `metric`),
  its `key` (the definition's id, for example a segment's `segmentId`) and the stored `document`.
- `loss` lists the stored records the export could not read. A file with any loss is refused on import, because
  importing it would drop those records without a trace.
- `sources` names each data source the documents use, by name and sub-type, so the file can be imported where the
  source has another id.

The same file can be written in YAML.

## Export

`GET /namespaces/{namespaceId}/export-metrics?documentFormat=coa-native` answers the file in `content`. Options:

- `&format=s3` writes the file to S3 and answers a download URL instead, for a file too large for one response.
- `&as=yaml` writes the file in YAML instead of JSON.
- `&kind=segment&key=<segmentId>` answers a file with that one definition, the sources it uses, and an empty `loss`.
  A definition that doesn't exist, or that your grant hides, answers 404 either way.

The file holds only the definitions you may read.

## Import

`POST /namespaces/{namespaceId}/import-metrics` with `documentFormat: "coa-native"` and the file in `content` (JSON or YAML), or with the `s3Key` of a
file uploaded through `POST /namespaces/{namespaceId}/import-osi/upload-url`.

- An import writes every definition or none.
- Each definition keeps its id.
- Each source in `sources` is found in the target namespace by its name and sub-type, and the file's ids are
  rewritten to it. A source that matches none, or more than one, is answered 404 with its name before anything is
  written. Register the source in the target namespace first.
- A file that holds SQL definitions refuses the entire import with `400 sql_in_coa_native`; no graph
  or SQL definition, or carried extension, is committed. Import SQL definitions with `documentFormat: "ossie"`.
- `dryRun: true` validates the same file without writing or publishing; its refusal is in `result.validation`.

## Backing up and restoring a namespace

1. Export the namespace's graph definitions: `GET .../export-metrics?documentFormat=coa-native&format=s3`, and keep the downloaded file.
2. Export its SQL definitions as Ossie and its metrics as a metric-record file the same way, if it has any.
3. To restore, or to copy into another environment, register the same data sources there (same names and
   sub-types), then import each file into the target namespace.
