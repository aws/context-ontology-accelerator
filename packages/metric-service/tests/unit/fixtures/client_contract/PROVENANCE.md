# Client contract bodies

These are the request bodies the served clients actually send, built by their own code and replayed through the
handler by `test_client_contract.py`. Each file records the client head it was built from.

- **`demo_ui.json` (`{client, head, bodies}`):** the demo panel's `buildRequest` and `exactJsonStringify`, from
  the demo UI's head.
  - **Steps:** the affinity presentation spec's steps 2 to 7, as `capture_demo_ui.ts` lists them.
    Steps 2 to 4 list members: YouTube > 0.8; the three-condition AND; YouTube TV lowered to 0.5.
    Step 5 counts YouTube > 0.8 AND NOT YouTube TV > 0.5. Step 6 counts YouTube > 0.5 AND sports > 0.5 by DMA.
    Step 7 counts SportsNet > 0.7 OR sports > 0.9.
  - **Catalog:** the panel's catalog is `panel_catalog.json`, the local API's
    `GET /namespaces/<affinity>/evaluate-metrics/catalog`.
  - **Wire form:** the values are raw JSON strings, as the panel puts them on the wire.
- **`nl_frontend.json` (`{client, head, bodies}`):** `coa_serve.tier1.nl_frontend.resolve.resolve(prompt,
  "affinity-cohort").body` from the plain-language front end's head, for the prompts in `nl_prompts.json`.
  - **Prompts:** dev-split rows of the cohort question set, plus hand prompts. Prompts that
    the front end declines are left out.
- **How they are built:** `capture.sh <demo-ui rev> <nl-frontend rev> <out>`, in this folder. It reads both repositories read-only (`git archive`), bundles the panel with esbuild
  0.25.12 using the tsconfig path aliases, and runs the front end's `resolve`.
- **Kept fresh:** `check_fresh.sh`, in this folder, rebuilds both
  files from the clients' current branch heads. It fails when a body differs, so a client change that alters what
  it sends cannot pass with stale fixtures. Run it by hand when a client changes what it sends. The client
  checkouts are named by `DEMO_UI_REPO` and `NL_FRONTEND_REPO`, their branches by `DEMO_UI_BRANCH` and
  `NL_FRONTEND_BRANCH`; without them the scripts stop. `ESBUILD` names esbuild 0.25.12 (default: the one
  on `PATH`), and `CONTRACT_PYTHON` a Python with the front end's dependencies. To refresh, recapture into this folder.
