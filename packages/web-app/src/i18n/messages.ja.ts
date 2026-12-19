// Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
// SPDX-License-Identifier: Apache-2.0

/**
 * Japanese message catalogue (data only), keyed by the English copy (see
 * ./appMessages). Keep placeholders identical to the English key.
 */
export const MESSAGES_JA = {
  Info: "情報",
  "Close info": "情報を閉じる",
  Scan: "スキャン",
  Sources: "データソース",
  Ontology: "オントロジー",
  Induction: "誘導",
  Explorer: "エクスプローラー",
  Metrics: "メトリクス",
  Governance: "ガバナンス",
  Rules: "ルール",
  Constraints: "制約",
  // Governance > Rules.
  // Governance > Rules — draft-rule warnings (plain-language, jargon-free).
  // Keyed by engine warning code (nl_generator.WARNING_CODES); copy avoids
  // "rule"/"constraint"/"SHACL"/"Turtle" per the no-jargon UI direction.
  "We couldn't generate this rule right now. Please try again.":
    "現在このルールを生成できませんでした。もう一度お試しください。",
  "We couldn't turn this description into a rule. Try rephrasing it.":
    "この説明をルールに変換できませんでした。言い換えてお試しください。",
  "We couldn't turn this into logic the system can run, so it's recorded as a note only (not checked against your data). Add the rule logic directly to make it runnable.":
    "これをシステムが実行できるロジックに変換できなかったため、メモとしてのみ記録しました（データに対してルールされません）。ルールロジックを直接追加すると実行可能になります。",
  "Pick which record type this rule applies to and we can run it automatically.":
    "このルールを適用するレコードの種類を選択すると、自動的に実行できます。",
  "Say which field this rule applies to and we can run it automatically.":
    "このルールを適用するフィールドを指定すると、自動的に実行できます。",
  "We couldn't turn this into logic the system can run, so it's recorded as a note only (not checked against your data).":
    "これをシステムが実行できるロジックに変換できなかったため、メモとしてのみ記録しました（データに対してチェックされません）。",
  // Governance > Rules — "Describe & generate" (NL authoring) UI.
  "Describe & generate": "説明して生成",
  'Describe what should be true — about one field (e.g. "amount must be 0 or more") or comparing fields (e.g. "resolved date on or after filed date"). We\'ll generate the rule and run it against your data.':
    "何が正しいべきかを説明してください。1つのフィールドについて（例：「金額は0以上」）、またはフィールド同士を比較して（例：「解決日は申請日以降」）。ルールを生成し、データに対して実行します。",
  "Describe the rule": "ルールを説明",
  "e.g. the resolved date must be on or after the filed date":
    "例：解決日は申請日以降でなければならない",
  "A rule is something your data must follow — e.g. a claim must have a claim ID, an amount must be 0 or more, or a resolved date must be on or after the filed date. Describe it below and we'll turn it into a rule the system can run against your data.":
    "ルールとは、データが従うべき条件です。例：請求には請求IDが必要、金額は0以上、解決日は申請日以降でなければならない。以下に記述すると、システムがデータに対して実行できるルールに変換します。",
  Generate: "生成",
  "Edit the rule (SHACL)": "ルールを編集（SHACL）",
  "Write the rule logic by hand in SHACL (Turtle). Use this when you'd rather author the rule directly instead of describing it. It's validated and merged verbatim into the published artifact.":
    "ルールのロジックを SHACL（Turtle）で手書きします。説明する代わりにルールを直接記述したい場合に使用します。検証されたうえで、公開アーティファクトにそのまま統合されます。",
  "A rule is something your data must follow. Value rules look at a single field on its own — e.g. an amount must be 0 or more. Cross-field rules compare fields or records — e.g. a resolved date must fall on or after the filed date. Describe a rule in plain language and we'll turn it into something the system can run against your data.":
    "ルールとは、データが従うべき条件です。値ルールは単一のフィールドだけを見ます（例：金額は0以上）。フィールド間ルールはフィールドやレコードを比較します（例：解決日は申請日以降でなければならない）。ルールを平易な言葉で記述すると、システムがデータに対して実行できるものに変換します。",
  "Rules for this namespace will appear here.":
    "この名前空間のルールがここに表示されます。",
  "Rules your data must follow, checked automatically against query results.":
    "データが従うべきルール。クエリ結果に対して自動的にチェックされます。",
  "Rules applied to this namespace's answers. Author or review rules here, then Publish to make the Active ones take effect at query time.":
    "この名前空間の回答に適用されるルール。ここでルールを作成またはレビューし、公開して有効なものをクエリ時に反映させます。",
  "No ontology published yet": "オントロジーはまだ公開されていません",
  "This namespace has no published ontology":
    "この名前空間には公開されたオントロジーがありません",
  "You can author and import rules now, but they won't be enforced — and “Infer from ontology” is unavailable — until this namespace has a published ontology.":
    "ルールの作成やインポートは今すぐ可能ですが、この名前空間にオントロジーが公開されるまで、ルールは適用されず、「オントロジーから推論」も利用できません。",
  "This namespace's ontology is gone. Rules published earlier may still be enforced from the last published version, but you can't re-publish or infer new rules until an ontology is published again. Existing rules are kept.":
    "この名前空間のオントロジーがなくなりました。以前に公開されたルールは最後に公開されたバージョンから引き続き適用される場合がありますが、オントロジーが再び公開されるまで、再公開や新しいルールの推論はできません。既存のルールは保持されます。",
  "Unavailable until this namespace has a published ontology — there is no schema to infer rules from. Import rules from a file, or author them directly, instead.":
    "この名前空間にオントロジーが公開されるまで利用できません。ルールを推論するスキーマがありません。代わりにファイルからルールをインポートするか、直接作成してください。",
  "Can't publish — this namespace has no published ontology to compile rules against. Publish an ontology first.":
    "公開できません。この名前空間にはルールをコンパイルするための公開されたオントロジーがありません。先にオントロジーを公開してください。",
  "Rule definition (SHACL)": "ルール定義（SHACL）",
  "This rule was generated from the ontology and compiled to SHACL below. Edit it directly — your changes become the rule's definition. It's validated when you save.":
    "このルールはオントロジーから生成され、以下の SHACL にコンパイルされました。直接編集してください。変更内容がルールの定義になります。保存時に検証されます。",
  "Compiling the rule definition…": "ルール定義をコンパイルしています…",
  "Couldn't compile this rule to SHACL. It may need a published ontology before it can be edited.":
    "このルールを SHACL にコンパイルできませんでした。編集する前に、公開されたオントロジーが必要な場合があります。",
  "Review or correct this suggested rule before deciding — opens the editor. Your edits are saved while it stays Pending review.":
    "判断する前にこの提案されたルールを確認または修正します。エディターが開きます。編集内容はレビュー保留中の間保存されます。",
  "Apply every Active rule to this namespace. This is what takes effect at query time; pending rules are not applied until approved.":
    "この名前空間にすべての有効なルールを適用します。これがクエリ時に反映されます。保留中のルールは承認されるまで適用されません。",
  "Nothing to publish yet — approve at least one rule (set it Active) first. Publishing with nothing active would remove all rules currently applied.":
    "公開するものがありません。まず少なくとも1つのルールを承認（有効化）してください。有効なルールがない状態で公開すると、現在適用中のすべてのルールが削除されます。",
  "Plain-language explanation of what this rule verifies and why.":
    "このルールが何をなぜ検証するのかを平易な言葉で説明します。",
  "e.g. Claim must have a claim ID": "例：請求には請求IDが必須",
  "e.g. Resolved date on or after filed date": "例：解決日は申請日以降",
  "{n} rule(s) pending review — approve the ones you want, then Publish to apply them.":
    "{n}件のルールがレビュー待ちです。必要なものを承認し、公開して適用してください。",
  // Governance > Rules — import formats (TTL/doc/CSV) + infer-vs-import clarity.
  "Import rules": "ルールをインポート",
  "Import rules from a file": "ファイルからルールをインポート",
  "Supported formats": "サポートされる形式",
  "Import existing rules from a file. A single file may contain both value rules and cross-field rules — they are separated automatically and held as Pending review before they take effect.":
    "既存のルールをファイルからインポートします。1 つのファイルに値ルールとフィールド間ルールの両方を含めることができ、自動的に分離され、有効になる前にレビュー待ちとして保持されます。",
  "Turtle (.ttl) — SHACL shapes. Constraints and rules in the same file are detected and split automatically.":
    "Turtle (.ttl) — SHACL シェイプ。同じファイル内の制約とルールは自動的に検出され分割されます。",
  "CSV (.csv) — one rule per row; columns: name, class_uri, property, description.":
    "CSV (.csv) — 1 行につき 1 ルール。列: name、class_uri、property、description。",
  "Turtle, document (PDF/Markdown/text), or CSV.":
    "Turtle、ドキュメント (PDF/Markdown/テキスト)、または CSV。",
  "Generate suggested rules from this namespace's ONTOLOGY SCHEMA (its classes and properties) using an LLM — use this when you have no rules yet and want a starting point. To bring in rules you already have in a file instead, use Import. Suggestions land as Pending review; nothing takes effect until you approve and publish.":
    "この名前空間のオントロジースキーマ（クラスとプロパティ）から LLM を使って推奨ルールを生成します。まだルールがなく出発点が欲しい場合に使用します。すでにファイルにあるルールを取り込む場合はインポートを使用してください。提案はレビュー待ちとして保持され、承認して公開するまで有効になりません。",
  // Governance > Rules — page/form help copy, publish gating, row-action hints.
  "Suggest constraints automatically from this namespace's ontology. Suggestions land as Pending review — nothing takes effect until you approve and publish.":
    "この名前空間のオントロジーから制約を自動的に提案します。提案はレビュー保留中として登録され、承認して公開するまで有効になりません。",
  "Upload a CSV to generate rules for review.":
    "CSV をアップロードしてレビュー用のルールを生成します。",
  "Upload a CSV to auto-generate rules. Generated rules are held as Pending review before they take effect.":
    "CSV をアップロードしてルールを自動生成します。生成されたルールは有効になる前にレビュー保留中として保持されます。",
  "Approve this rule — it becomes Active and is included the next time you Publish.":
    "このルールを承認します — 有効になり、次回の公開時に含まれます。",
  "Some rules could not be checked ({reason}); the results shown are from the rules that ran.":
    "一部のルールを確認できませんでした（{reason}）。表示されている結果は実行されたルールのものです。",
  "Approve this rule again — it becomes Active and is included the next time you Publish.":
    "このルールを再承認します — 有効になり、次回の公開時に含まれます。",
  "Reject this rule — it is Disabled and never published.":
    "このルールを却下します — 無効になり、公開されません。",
  "Edit this rule's definition.": "このルールの定義を編集します。",
  "Delete this rule permanently.": "このルールを完全に削除します。",
  "Define a rule for this namespace. New rules are Active immediately; inferred/imported rules are reviewed here before they take effect.":
    "この名前空間のルールを定義します。新しいルールは即座に有効になります。推論／インポートされたルールは有効になる前にここでレビューされます。",
  "The ontology class this rule targets, e.g. http://example.org/insurance#Claim. Required for the rule to compile and publish.":
    "このルールが対象とするオントロジークラス（例: http://example.org/insurance#Claim）。ルールをコンパイルして公開するために必要です。",
  "The property on that class this rule applies to (optional for some rule types).":
    "このルールが適用されるクラスのプロパティ（一部のルールタイプでは任意）。",
  Home: "ホーム",
  Serve: "提供",
  Playground: "プレイグラウンド",
  "MCP Server": "MCP サーバー",
  Administration: "管理",
  Namespaces: "名前空間",
  Identity: "ID 管理",
  "System Health": "システム状態",
  // Breadcrumb labels for the last crumb of create / connect pages.
  Create: "作成",
  Connect: "接続",
  "Namespace: {name}": "名前空間: {name}",
  Loading: "読み込み中",
  // Switcher text when the namespace asked for cannot be opened.
  "Not found or not accessible": "見つからないか、アクセスできません",
  "Could not be loaded": "読み込めませんでした",
  "Namespace switcher": "名前空間の切り替え",
  Namespace: "名前空間",
  "No namespaces — create one first":
    "名前空間がありません — 先に作成してください",
  "Switch to light mode": "ライトモードに切り替え",
  "Switch to dark mode": "ダークモードに切り替え",
  "Light mode": "ライトモード",
  "Dark mode": "ダークモード",
  Settings: "設定",
  "Switch to comfortable density": "標準の表示密度に切り替え",
  "Switch to compact density": "コンパクト表示に切り替え",
  Language: "言語",
  "English (en)": "英語 (en)",
  "Japanese (ja)": "日本語 (ja)",
  "Namespace language": "名前空間の言語",
  "Set when the namespace was created and cannot be changed.":
    "名前空間の作成時に決まり、変更できません。",
  "Text COA generates (descriptions, synonyms, and labels for document sources) uses this language. Source text and table and column names are kept as-is.":
    "COA が生成するテキスト（説明文、同義語、ドキュメントソースのラベル）はこの言語で作られます。ソースの本文と、テーブル名・列名はそのまま使われます。",
  "The language cannot be changed after the namespace is created, and it must match the language of the sources you connect. To use a different language, create a new namespace.":
    "言語は名前空間の作成後に変更できず、接続するソースの言語と一致している必要があります。別の言語を使うには、新しい名前空間を作成してください。",
  "Confirm namespace language": "名前空間の言語の確認",
  "Confirm and create": "確認して作成",
  "The language cannot be changed": "言語は変更できません",
  "This namespace will be created in this language. The language cannot be changed later, and it must match the language of the sources you connect. To use a different language, you must create a new namespace.":
    "この名前空間はこの言語で作成されます。言語は後から変更できず、接続するソースの言語と一致している必要があります。別の言語を使うには、新しい名前空間を作成する必要があります。",
  "User menu": "ユーザーメニュー",
  Profile: "プロフィール",
  "Sign out": "サインアウト",
  Breadcrumbs: "パンくずリスト",
  "Please select or create a namespace first.":
    "先に名前空間を選択または作成してください。",
  "Get started": "開始する",
  "Close Get started": "「開始する」を閉じる",
  "AI Platform · Context Layer": "AI プラットフォーム · コンテキスト層",
  "The governed context layer for enterprise AI.":
    "エンタープライズ AI のためのガバナンスされたコンテキスト層。",
  "Connect to your Glue and SageMaker catalogs, induce a W3C-standard semantic model, and serve it to analysts and AI agents over MCP.":
    "Glue と SageMaker のカタログに接続し、W3C 標準のセマンティックモデルを誘導して、MCP 経由でアナリストや AI エージェントに提供します。",
  "Welcome, {name}.": "ようこそ、{name} さん。",
  "Create a namespace and connect your first source in a few guided steps.":
    "ガイドに沿って名前空間を作成し、最初のデータソースを接続します。",
  "View namespaces": "名前空間を表示",
  "How it works": "仕組み",
  "Point Context Ontology Accelerator at your Glue and SageMaker catalogs. It inventories tables and columns, then previews AI-generated business context for your review.":
    "Context Ontology Accelerator を Glue と SageMaker のカタログに接続します。テーブルと列を収集し、AI が生成した業務コンテキストをレビュー用に提示します。",
  "Draft a W3C-standard ontology over scanned catalogs. Author validation rules, define governed metrics, and publish through a versioned workflow.":
    "スキャンしたカタログから W3C 標準のオントロジーを作成します。検証ルールとガバナンス対象のメトリクスを定義し、バージョン管理されたワークフローで公開します。",
  "Expose the governed surface to analysts and agents. Every request flows through policy enforcement, with every decision logged.":
    "ガバナンスされた情報をアナリストやエージェントに提供します。すべてのリクエストにポリシーを適用し、判断を記録します。",
  Policy: "保険契約",
  Coverage: "補償",
  Party: "関係者",
  Claim: "保険金請求",
  Payment: "支払い",
  Agent: "代理店",
  Endorsement: "契約変更",
  "Choose your domain": "対象ドメインを選ぶ",
  "Pick the business area you want to model first and what you intend to use it for. You can always expand scope later.":
    "最初にモデル化する業務領域と利用目的を選びます。範囲は後から拡張できます。",
  "Connect a data source": "データソースを接続する",
  "Point Context Ontology Accelerator at a Glue catalog, database, or upload a file. It scans your schema and generates a draft set of concepts automatically.":
    "Glue カタログやデータベースに接続するか、ファイルをアップロードします。スキーマをスキャンし、概念の草案を自動生成します。",
  "Curate induced concepts": "誘導された概念を整理する",
  "Review what Context Ontology Accelerator found — accept, reject, merge, or refine proposed concepts before they go live. Work through a few at a time.":
    "Context Ontology Accelerator が見つけた候補を確認し、公開前に承認、却下、統合、修正します。少しずつ進められます。",
  "Test with a question": "質問でテストする",
  "Ask a natural-language question and see how your ontology grounds the answer. This is your proof of value — even a few concepts make a difference.":
    "自然言語で質問し、オントロジーが回答をどのように根拠付けるか確認します。少数の概念でも効果を確認できます。",
  "Set up your governed context layer in a few steps.":
    "数ステップでガバナンスされたコンテキスト層を構築します。",
  "Sign in": "サインイン",
  "Sign in failed. Please try again.":
    "サインインに失敗しました。もう一度お試しください。",
  Standard: "標準",
  "Deep Reasoning": "深い推論",
  "The SPARQL and SQL Deep Reasoning generated and {engine} executed.":
    "深い推論が生成し、{engine} が実行した SPARQL と SQL。",
  "Choose what you meant, or answer in your own words.":
    "意図に近いものを選ぶか、ご自身の言葉で回答してください。",
  "Possible meanings": "考えられる意味",
  "Your own answer": "ご自身の回答",
  "Send answer": "回答を送信",
  "Your answer can be at most {max} characters.":
    "回答は {max} 文字以内で入力してください。",
  "Your answer was not sent. Try again in a moment.":
    "回答を送信できませんでした。しばらくしてからもう一度お試しください。",
  "New chat": "新しいチャット",
  Rationale: "根拠",
  "Query endpoint not configured. Add serveRuntimeArn to runtime-config.json.":
    "クエリエンドポイントが設定されていません。runtime-config.json に serveRuntimeArn を追加してください。",
  "No namespace selected. Choose one from the top navigation.":
    "名前空間が選択されていません。上部ナビゲーションから選択してください。",
  "Previous session history may not have loaded":
    "以前のセッション履歴を読み込めなかった可能性があります",
  Connecting: "接続中",
  "Restoring session": "セッションを復元中",
  "Loading earlier messages": "以前のメッセージを読み込み中",
  "Load earlier messages": "以前のメッセージを読み込む",
  "Learn more": "詳細",
  "Context Ontology Accelerator on GitHub":
    "GitHub の Context Ontology Accelerator",
  "Ask a business question in plain language. Context Ontology Accelerator routes through three tiers — cheapest first — and falls through gracefully when a tier can't answer.":
    "業務上の質問を自然な言葉で入力します。Context Ontology Accelerator は低コストなものから 3 つの層を順に使い、ある層で回答できない場合は次の層へ移ります。",
  "Three-tier resolution": "3 層の解決方式",
  "Tier 1 — metric.": "Tier 1 — メトリクス。",
  "Synonym table → pre-compiled SQL → Athena. Zero LLM calls. Deterministic; the number a CFO sees in a dashboard equals the number an agent returns over MCP.":
    "同義語テーブル → 事前コンパイル済み SQL → Athena。LLM 呼び出しはありません。決定的に動作し、ダッシュボードの数値と MCP 経由でエージェントが返す数値が一致します。",
  "Tier 2 — ontology.": "Tier 2 — オントロジー。",
  "NL → SPARQL (LLM) → VKG → SQL → Athena. Grounded in the formal data model, not table-name guessing.":
    "自然言語 → SPARQL（LLM）→ VKG → SQL → Athena。テーブル名の推測ではなく、正式なデータモデルに根拠を置きます。",
  "Tier 3 — knowledge.": "Tier 3 — ナレッジ。",
  "Parallel vector + graph retrieval → LLM synthesis. Always cites which documents informed the answer.":
    "ベクトル検索とグラフ検索を並列実行 → LLM で合成。回答の根拠となった文書を常に引用します。",
  "Boundary controls (cross-cutting)": "境界制御（全層共通）",
  "authorize on (principal, action, resource) before any tier runs.":
    "各層を実行する前に（principal、action、resource）で認可します。",
  "content filter on prompts and outputs.":
    "プロンプトと出力にコンテンツフィルターを適用します。",
  "Demos to try": "試せるデモ",
  Status: "ステータス",
  Created: "作成日時",
  Updated: "更新日時",
  Active: "アクティブ",
  Archived: "アーカイブ済み",
  Deleting: "削除中",
  Deleted: "削除済み",
  "Delete failed": "削除失敗",
  "All statuses": "すべてのステータス",
  Activate: "有効化",
  Archive: "アーカイブ",
  Delete: "削除",
  selected: "選択済み",
  "No namespaces": "名前空間がありません",
  "Create your first namespace to start building a semantic context.":
    "最初の名前空間を作成して、セマンティックコンテキストの構築を始めます。",
  "Create namespace": "名前空間を作成",
  "No matches": "一致する項目がありません",
  "No namespaces matched the filter criteria.":
    "フィルター条件に一致する名前空間はありません。",
  "Namespace deletion blocked": "名前空間の削除がブロックされました",
  "Loading namespaces": "名前空間を読み込み中",
  "Namespace selection": "名前空間の選択",
  "{count} namespaces selected": "{count} 件の名前空間を選択中",
  "Select {name}": "{name} を選択",
  "Displaying namespaces {first} to {last} of {total}":
    "名前空間 {first}〜{last} 件を表示（全 {total} 件）",
  "Namespaces partition the semantic graph into isolated scopes. Each namespace has its own data sources, ontology, and access policies.":
    "名前空間はセマンティックグラフを独立したスコープに分割します。各名前空間は固有のデータソース、オントロジー、アクセスポリシーを持ちます。",
  Refresh: "更新",
  "Change status": "ステータスを変更",
  "Status update failed: {message}":
    "ステータスの更新に失敗しました: {message}",
  "This action is unavailable for the current status.":
    "現在のステータスではこの操作を実行できません。",
  "Filter namespaces": "名前空間をフィルター",
  "Find namespaces": "名前空間を検索",
  "{count} matches": "{count} 件一致",
  "Filter by status": "ステータスでフィルター",
  Preferences: "設定",
  Confirm: "確認",
  Cancel: "キャンセル",
  "Page size": "ページサイズ",
  "10 namespaces": "10 件",
  "20 namespaces": "20 件",
  "50 namespaces": "50 件",
  "Wrap lines": "行を折り返す",
  "Wrap long text to multiple lines.": "長いテキストを複数行に折り返します。",
  "Striped rows": "行を縞表示",
  "Alternate row background.": "行の背景色を交互に変えます。",
  Density: "表示密度",
  "Use compact density for scanning.":
    "一覧を確認しやすいコンパクト表示を使用します。",
  "Column preferences": "列の設定",
  "Customize column visibility and order.":
    "列の表示・非表示と順序を設定します。",
  "Delete namespace “{name}”?": "名前空間「{name}」を削除しますか？",
  "This action cannot be undone": "この操作は元に戻せません",
  "Deleting this namespace permanently removes all of its resources:":
    "この名前空間を削除すると、次のリソースが完全に削除されます:",
  "All data sources and their discovered metadata":
    "すべてのデータソースと検出されたメタデータ",
  "All metric definitions": "すべてのメトリクス定義",
  "All ontology data (classes, properties, induced graphs)":
    "すべてのオントロジーデータ（クラス、プロパティ、誘導グラフ）",
  "Role and permission grants scoped to this namespace":
    "この名前空間に限定されたロールと権限の付与",
  "The Athena workgroup and DataZone project":
    "Athena ワークグループと DataZone プロジェクト",
  "Deletion runs in the background. The namespace remains in Deleting status until it completes, and deleted data cannot be recovered.":
    "削除はバックグラウンドで実行されます。完了するまで名前空間は削除中の状態になり、削除したデータは復元できません。",
  "Type “{name}” to confirm": "確認のため「{name}」と入力",
  "Namespace name is required.": "名前空間名は必須です。",
  "Name must start with a lowercase letter and contain only lowercase letters, numbers, and hyphens.":
    "名前は小文字で始め、小文字、数字、ハイフンのみを使用してください。",
  "Create a new namespace to partition your semantic graph into an isolated scope.":
    "セマンティックグラフを独立したスコープに分割する新しい名前空間を作成します。",
  Unauthorized: "権限がありません",
  "Error creating namespace": "名前空間の作成エラー",
  "Namespace details": "名前空間の詳細",
  "Namespace name": "名前空間名",
  "Machine-friendly identifier: {name}": "システム用の識別子: {name}",
  "Description - optional": "説明（任意）",
  "A brief description of the namespace purpose.":
    "名前空間の目的を簡潔に説明します。",
  "e.g., Insurance Prod": "例: 保険本番",
  "e.g., Production namespace for insurance domain data":
    "例: 保険ドメインデータの本番用名前空間",
  "Failed to load namespace: {message}":
    "名前空間を読み込めませんでした: {message}",
  "Namespace not found": "名前空間が見つかりません",
  Edit: "編集",
  Permissions: "権限",
  Summary: "概要",
  "Namespace ID": "名前空間 ID",
  Name: "名前",
  Owner: "所有者",
  "VKG health": "VKG の状態",
  Unavailable: "利用不可",
  Provisioning: "準備中",
  "The VKG translation service is running and able to translate queries.":
    "VKG 変換サービスは稼働中で、クエリを変換できます。",
  "A VKG task is running but its health check is failing, so it cannot translate queries (for example, the published mapping could not be loaded). Queries will fail — check the container's health status.":
    "VKG タスクは稼働していますがヘルスチェックに失敗しているため、クエリを変換できません（公開済みマッピングを読み込めない場合など）。クエリは失敗します。コンテナのヘルス状態を確認してください。",
  "The VKG service exists but is not serving — queries will fail.":
    "VKG サービスは存在しますが提供できない状態のため、クエリは失敗します。",
  "The VKG service is starting up (deployment in progress) and is expected to become healthy shortly.":
    "VKG サービスを起動中です（デプロイ進行中）。まもなく正常になる見込みです。",
  "No VKG service is deployed yet for this namespace, or its state could not be determined.":
    "この名前空間には VKG サービスがまだデプロイされていないか、状態を確認できません。",
  Description: "説明",
  Ontologies: "オントロジー",
  "Source name": "データソース名",
  Type: "種類",
  Database: "データベース",
  Tables: "テーブル",
  "Loading sources…": "データソースを読み込み中…",
  "Failed to load sources: {message}":
    "データソースを読み込めませんでした: {message}",
  "No sources in this namespace.": "この名前空間にはデータソースがありません。",
  "Failed to load ontologies": "オントロジーを読み込めませんでした",
  Classes: "クラス",
  Properties: "プロパティ",
  "Loading ontologies…": "オントロジーを読み込み中…",
  "Failed to load ontologies: {message}":
    "オントロジーを読み込めませんでした: {message}",
  "Your role doesn't include access to this namespace's data sources.":
    "あなたのロールには、この名前空間のデータソースへのアクセス権が含まれていません。",
  "Your role doesn't include access to this namespace's ontology.":
    "あなたのロールには、この名前空間のオントロジーへのアクセス権が含まれていません。",
  "You can still query this namespace in the Playground.":
    "プレイグラウンドでは、この名前空間に対して引き続きクエリを実行できます。",
  "You can still query this namespace in the {playground}.":
    "{playground}では、この名前空間に対して引き続きクエリを実行できます。",
  "Your role doesn't include access to this metric's source schema.":
    "あなたのロールには、このメトリクスのソーススキーマへのアクセス権が含まれていません。",
  "Your role doesn't include access to source schemas, so metrics can't be exported.":
    "あなたのロールにはソーススキーマへのアクセス権が含まれていないため、メトリクスをエクスポートできません。",
  "This metric's definition is hidden for your role, so it can't be edited.":
    "このメトリクスの定義はあなたのロールでは非表示のため、編集できません。",
  "No ontologies in this namespace yet.":
    "この名前空間にはまだオントロジーがありません。",
  Metric: "メトリクス",
  "Data source": "データソース",
  "Rule validation": "ルール検証",
  "Rule blocking": "ルールブロック",
  "Checking rules": "ルールを確認中",
  "Withholding non-conforming rows": "非準拠の行を除外中",
  Table: "テーブル",
  "Loading metrics…": "メトリクスを読み込み中…",
  "Failed to load metrics: {message}":
    "メトリクスを読み込めませんでした: {message}",
  "The graph metrics could not be read: {message}. Only the SQL metrics are listed.":
    "グラフメトリクスを読み込めませんでした: {message}。SQL メトリクスのみを表示しています。",
  "A preview the console builds from the definition, with parameter defaults filled in; a parameter with no default stays a variable. Evaluate builds and checks its own query, scoped to the source's graph, and the Evaluate page shows it with each answer. The body is shown as stored. Read-only.":
    "定義からコンソールが作成するプレビューです。パラメーターの既定値を代入し、既定値のないパラメーターは変数のまま残します。評価ではソースのグラフに限定した独自のクエリを作成・検査し、評価ページで各回答とともに表示します。本体は保存されているとおりに表示します。読み取り専用です。",
  Preview: "プレビュー",
  "No metrics in this namespace yet.":
    "この名前空間にはまだメトリクスがありません。",
  "Failed to update namespace": "名前空間を更新できませんでした",
  "Edit namespace": "名前空間を編集",
  Save: "保存",
  "Display name": "表示名",
  "Back to namespace": "名前空間に戻る",
  "{name} — Permissions": "{name} — 権限",
  Scope: "スコープ",
  "Built-in": "組み込み",
  Yes: "はい",
  No: "いいえ",
  None: "なし",
  All: "すべて",
  "Failed to load members: {message}":
    "メンバーを読み込めませんでした: {message}",
  "No members in this namespace.": "この名前空間にはメンバーがいません。",
  "No members match the filter.": "フィルターに一致するメンバーはいません。",
  "Failed to revoke {failed} of {total}: {principals}":
    "{total} 件中 {failed} 件の権限を取り消せませんでした: {principals}",
  "Members ({count})": "メンバー（{count}）",
  "Loading members…": "メンバーを読み込み中…",
  "Namespace members": "名前空間のメンバー",
  "Member selection": "メンバーの選択",
  "{count} members selected": "{count} 件のメンバーを選択中",
  "Select grant for {principal}": "{principal} の権限付与を選択",
  Revoke: "取り消す",
  "Grant access": "アクセス権を付与",
  "Users with access to this namespace": "この名前空間にアクセスできるユーザー",
  "Filter members": "メンバーをフィルター",
  "Find members": "メンバーを検索",
  "Roles ({count})": "ロール（{count}）",
  "Loading roles…": "ロールを読み込み中…",
  "Namespace roles": "名前空間のロール",
  "Failed to load roles: {message}": "ロールを読み込めませんでした: {message}",
  "No roles defined for this namespace.":
    "この名前空間に定義されたロールはありません。",
  "Confirm revoke": "権限取り消しの確認",
  "Are you sure you want to revoke access for {count} principals?":
    "{count} 件のプリンシパルのアクセス権を取り消しますか？",
  Principal: "プリンシパル",
  "Granted by": "付与者",
  "Granted at": "付与日時",
  "Allowed tables": "許可されたテーブル",
  "Allowed metrics": "許可されたメトリクス",
  "Denied columns": "拒否された列",
  User: "ユーザー",
  Group: "グループ",
  Grant: "付与",
  Email: "メールアドレス",
  "Group name": "グループ名",
  "Principal ID is required": "プリンシパル ID は必須です",
  "Please enter a valid email address":
    "有効なメールアドレスを入力してください",
  "Group name may only contain letters, numbers, hyphens, underscores, and dots":
    "グループ名には英字、数字、ハイフン、アンダースコア、ドットのみ使用できます",
  "Failed to create grant": "権限を付与できませんでした",
  "Failed to load roles": "ロールを読み込めませんでした",
  "Select a role": "ロールを選択",
  "No roles available": "利用可能なロールがありません",
  "Table allowlist": "テーブル許可リスト",
  "Optional. Tables the principal may query. Add one per chip; blank means no table restriction.":
    "任意。プリンシパルがクエリできるテーブルです。チップごとに 1 件追加します。空の場合はテーブル制限を設けません。",
  "Column denylist": "列拒否リスト",
  "Optional. Per table, the columns the principal may not read.":
    "任意。テーブルごとに、プリンシパルが読み取れない列を指定します。",
  "Optional. Metrics the principal may read. Add one per chip.":
    "任意。プリンシパルが読み取れるメトリクスです。チップごとに 1 件追加します。",
  Glue: "Glue",
  JDBC: "JDBC",
  S3: "S3",
  "Custom connector": "カスタムコネクタ",
  Databricks: "Databricks",
  Upload: "アップロード",
  "10 sources": "10 件",
  "20 sources": "20 件",
  "50 sources": "50 件",
  "Source properties": "データソースのプロパティ",
  "Last updated": "最終更新",
  Approved: "承認済み",
  Completed: "完了",
  "Pending review": "レビュー待ち",
  "Re-scan review": "再スキャンのレビュー",
  Registered: "登録済み",
  Scanning: "スキャン中",
  Enriching: "エンリッチ中",
  "Approving…": "承認中…",
  "Rejecting…": "却下中…",
  "Approval failed": "承認失敗",
  "Rejection failed": "却下失敗",
  "Scan failed": "スキャン失敗",
  Stopping: "停止中",
  Stopped: "停止済み",
  "Stop failed": "停止失敗",
  Rejected: "却下済み",
  "No sources": "データソースがありません",
  "Connect a database or document source to get started.":
    "データベースまたは文書データソースを接続して開始します。",
  "Connect source": "データソースを接続",
  "Failed to load sources": "データソースを読み込めませんでした",
  "Loading sources": "データソースを読み込み中",
  "All sources registered in this namespace.":
    "この名前空間に登録されたすべてのデータソースです。",
  "Find sources": "データソースを検索",
  "Select visible columns": "表示する列を選択",
  "Wrap long text in table cells": "テーブルセル内の長いテキストを折り返します",
  "Alternate row background colors": "行の背景色を交互に変えます",
  "Source selection": "データソースの選択",
  "Metric “{name}” deleted.": "メトリクス「{name}」を削除しました。",
  "Failed to load metric: {message}":
    "メトリクスを読み込めませんでした: {message}",
  "Metric not found.": "メトリクスが見つかりません。",
  Unit: "単位",
  "Return type": "戻り値の型",
  "Defined by": "定義者",
  "Effective from": "有効開始日",
  "Default time grain": "既定の時間粒度",
  Source: "データソース",
  "Source table": "ソーステーブル",
  "Time grain": "時間粒度",
  Expressions: "式",
  Dialect: "SQL 方言",
  "SQL Expression": "SQL 式",
  "AI Context": "AI コンテキスト",
  Synonyms: "同義語",
  Instructions: "指示",
  Examples: "例",
  "Ontology Links": "オントロジーとのリンク",
  "No ontology classes linked. Edit this metric to associate it with classes from your ontology.":
    "オントロジークラスがリンクされていません。このメトリクスを編集して、オントロジーのクラスに関連付けてください。",
  "Delete metric": "メトリクスを削除",
  "Permanently delete metric {name}?":
    "メトリクス「{name}」を完全に削除しますか？",
  "This action cannot be undone. The metric will be removed from the ontology graph and will no longer be discoverable.":
    "この操作は元に戻せません。メトリクスはオントロジーグラフから削除され、検索できなくなります。",
  Day: "日",
  Week: "週",
  Month: "月",
  Quarter: "四半期",
  Year: "年",
  "Failed to search ontology classes":
    "オントロジークラスを検索できませんでした",
  "Name is required": "名前は必須です",
  "Description is required": "説明は必須です",
  "Data source is required": "データソースは必須です",
  "Source table is required": "ソーステーブルは必須です",
  "Choose a supported SQL dialect for every expression.":
    "すべての式で対応している SQL ダイアレクトを選択してください。",
  "At least one dialect expression is required":
    "1 つ以上の SQL 方言の式が必要です",
  "This is a fragment metric — it cannot also have a SQL expression. Remove the expressions.":
    "これはフラグメントメトリクスのため、SQL 式は指定できません。式を削除してください。",
  "Edit {name}": "{name} を編集",
  "Create metric": "メトリクスを作成",
  "Save changes": "変更を保存",
  "Basic information": "基本情報",
  "Alphanumeric and underscores, 1-128 characters":
    "英数字とアンダースコア、1〜128 文字",
  monthly_revenue: "monthly_revenue",
  "Display label (optional)": "表示名（任意）",
  "Shown in the console instead of the name. Questions are not matched against it; use synonyms for that.":
    "コンソールで名前の代わりに表示します。質問との照合には使いません（照合には同義語を使います）。",
  "{count}/{max} characters, counted after Unicode NFC normalization":
    "{count}/{max} 文字（Unicode の NFC 正規化後に数えます）",
  "Display label must be {max} characters or fewer":
    "表示名は {max} 文字以内で入力してください",
  "Monthly revenue": "月次売上",
  "Display label": "表示名",
  "Display label values": "表示名の値",
  "Total revenue from all orders in a calendar month":
    "暦月内のすべての注文による総売上",
  "Select a data source": "データソースを選択",
  "No sources available": "利用可能なデータソースがありません",
  "Select a table": "テーブルを選択",
  "Loading tables": "テーブルを読み込み中",
  "No tables found for this source":
    "このデータソースにはテーブルが見つかりません",
  "The pasted table {table} is not one of this source's tables. Choose a table.":
    "貼り付けたテーブル {table} はこのデータソースのテーブルにありません。テーブルを選択してください。",
  "Select a data source first": "先にデータソースを選択してください",
  "Default time grain (optional)": "既定の時間粒度（任意）",
  "Default time granularity for aggregation (e.g., DAY, MONTH). Used when no grain is specified in a query.":
    "集計に使う既定の時間粒度（例: DAY、MONTH）。クエリで粒度が指定されていない場合に使用します。",
  "Unit (optional)": "単位（任意）",
  "Unit of measurement for the metric result (e.g., USD, claims, percentage).":
    "メトリクス結果の測定単位（例: USD、件数、パーセント）。",
  currency: "通貨",
  "Return type (optional)": "戻り値の型（任意）",
  "Add dialect": "SQL 方言を追加",
  Remove: "削除",
  "SUM(orders.total_amount)": "SUM(orders.total_amount)",
  "AI Context (optional)": "AI コンテキスト（任意）",
  "Alternative names users might use when asking about this metric.":
    "このメトリクスについて質問するときに利用者が使う可能性がある別名です。",
  "Add synonym and press Enter": "同義語を入力して Enter キーを押します",
  Add: "追加",
  "Guidance for the AI on when and how to use this metric.":
    "このメトリクスをいつ、どのように使うかを AI に伝える指示です。",
  "Use with order_date as time dimension.":
    "order_date を時間ディメンションとして使用します。",
  "Example natural language questions this metric answers.":
    "このメトリクスで回答できる自然言語の質問例です。",
  "Add example": "例を追加",
  Question: "質問",
  "What was the total revenue last month?": "先月の総売上はいくらですか？",
  "Ontology Links (optional)": "オントロジーとのリンク（任意）",
  "Ontology classes": "オントロジークラス",
  "Search for classes from your ontology to link to this metric.":
    "このメトリクスにリンクするクラスをオントロジーから検索します。",
  "Type to search classes…": "クラスを検索する文字列を入力…",
  "No classes found": "クラスが見つかりません",
  "Searching…": "検索中…",
  "Use: “{value}”": "「{value}」を使用",
  'Use: "{value}"': "「{value}」を使用",
  "20 metrics": "20 件",
  "50 metrics": "50 件",
  "100 metrics": "100 件",
  Dialects: "SQL 方言",
  "Name values": "名前の値",
  "Data source values": "データソースの値",
  "Source table values": "ソーステーブルの値",
  "Defined by values": "定義者の値",
  "No metrics": "メトリクスがありません",
  "No metrics matched the filter criteria.":
    "フィルター条件に一致するメトリクスはありません。",
  "Failed to load all metrics for the filtered operation: {message}":
    "フィルター対象の操作に必要なすべてのメトリクスを読み込めませんでした: {message}",
  "Unknown error": "不明なエラー",
  "Import started. Processing in the background…":
    "インポートを開始しました。バックグラウンドで処理しています…",
  "{count} created": "{count} 件作成",
  "{count} updated": "{count} 件更新",
  "{count} datasets resolved": "{count} 件のデータセットを解決",
  "Import successful: {result}.{warnings}":
    "インポートに成功しました: {result}。{warnings}",
  " Warnings: {warnings}": " 警告: {warnings}",
  "Import failed: {message}": "インポートに失敗しました: {message}",
  "Failed to read file: {message}": "ファイルを読み取れませんでした: {message}",
  "Download failed: {message}": "ダウンロードに失敗しました: {message}",
  "Deleted {count} metrics.{notFound}":
    "{count} 件のメトリクスを削除しました。{notFound}",
  " {count} not found.": " {count} 件は見つかりませんでした。",
  "Bulk delete failed: {message}": "一括削除に失敗しました: {message}",
  "No metrics selected to export.":
    "エクスポートするメトリクスが選択されていません。",
  "No metrics match the current filter to export.":
    "現在のフィルターに一致するエクスポート対象のメトリクスはありません。",
  "Cancelled filtered {operation}: the metric list failed to load completely ({message}).":
    "フィルター対象の {operation} を中止しました。メトリクス一覧を完全に読み込めませんでした（{message}）。",
  "Import in progress": "インポート中",
  "Processing metrics: {processed}/{total} ({created} created, {updated} updated). This page will update automatically.":
    "メトリクスを処理中: {processed}/{total}（{created} 件作成、{updated} 件更新）。このページは自動的に更新されます。",
  "Import complete: {created} created, {updated} updated.":
    "インポート完了: {created} 件作成、{updated} 件更新。",
  "Import failed after processing {processed}/{total} metrics.":
    "{processed}/{total} 件のメトリクスを処理した後にインポートが失敗しました。",
  " Errors: {errors}": " エラー: {errors}",
  "Loading metrics": "メトリクスを読み込み中",
  "Delete {count} selected": "選択中の {count} 件を削除",
  "Filter metrics": "メトリクスをフィルター",
  "Find metrics": "メトリクスを検索",
  "Delete metrics": "メトリクスを削除",
  "Delete {count} selected metrics": "選択中の {count} 件のメトリクスを削除",
  "Delete all {count} metrics matching: {filter}":
    "一致する {count} 件のメトリクスをすべて削除: {filter}",
  "Permanently delete {count} selected metrics? This action cannot be undone.":
    "選択中の {count} 件のメトリクスを完全に削除しますか？この操作は元に戻せません。",
  "This action cannot be undone.": "この操作は元に戻せません。",
  Export: "エクスポート",
  "Export all {count} metrics in this namespace":
    "この名前空間の {count} 件のメトリクスをすべてエクスポート",
  "Export {count} selected metrics":
    "選択中の {count} 件のメトリクスをエクスポート",
  "Export all {count} metrics matching: {filter}":
    "一致する {count} 件のメトリクスをすべてエクスポート: {filter}",
  "Export filtered metrics (no filter applied)":
    "フィルター対象のメトリクスをエクスポート（フィルター未適用）",
  "Export failed": "エクスポート失敗",
  Import: "インポート",
  "Import failed": "インポート失敗",
  "External ID (add to the role's trust policy)":
    "外部 ID（ロールの信頼ポリシーに追加）",
  "Context Ontology Accelerator presents this value when assuming the role above. Add it as an sts:ExternalId condition on that role's trust policy — without the condition the role is assumable on behalf of any namespace in this deployment.":
    "Context Ontology Accelerator は上記ロールを引き受けるときにこの値を提示します。ロールの信頼ポリシーに sts:ExternalId 条件として追加してください。この条件がない場合、このデプロイのどの名前空間からでもロールを引き受けられます。",
  "Copy External ID": "外部 ID をコピー",
  Copy: "コピー",
  "External ID copied": "外部 ID をコピーしました",
  "Failed to copy External ID": "外部 ID をコピーできませんでした",
  "Loading…": "読み込み中…",
  "Glue database": "Glue データベース",
  "JDBC database": "JDBC データベース",
  "Databricks SQL Warehouse": "Databricks SQL Warehouse",
  Documents: "文書",
  "Athena (default)": "Athena（既定）",
  "Query Glue/Iceberg tables via Amazon Athena.":
    "Amazon Athena で Glue/Iceberg テーブルをクエリします。",
  "Redshift Serverless": "Redshift Serverless",
  "Query Glue/Iceberg tables via Redshift Serverless (awsdatacatalog auto-mount).":
    "Redshift Serverless（awsdatacatalog 自動マウント）で Glue/Iceberg テーブルをクエリします。",
  "Role ARN must match pattern: arn:aws:iam::ACCOUNT:role/{prefix}-datasource-access-*":
    "ロール ARN は arn:aws:iam::ACCOUNT:role/{prefix}-datasource-access-* の形式に一致する必要があります",
  "Must be a full Lambda function ARN: arn:aws:lambda:REGION:ACCOUNT:function:NAME":
    "完全な Lambda 関数 ARN を指定してください: arn:aws:lambda:REGION:ACCOUNT:function:NAME",
  "Name is required.": "名前は必須です。",
  "Catalog ID is required.": "カタログ ID は必須です。",
  "Database name is required.": "データベース名は必須です。",
  "Redshift workgroup is required when the execution engine is Redshift.":
    "実行エンジンが Redshift の場合、Redshift ワークグループは必須です。",
  "Select a database engine.": "データベースエンジンを選択してください。",
  "Host is required.": "ホストは必須です。",
  "Port is required.": "ポートは必須です。",
  "Secrets Manager ARN is required.": "Secrets Manager ARN は必須です。",
  "Connector function ARN is required.": "コネクタ関数 ARN は必須です。",
  "Select at least one file.": "1 つ以上のファイルを選択してください。",
  "Maximum {count} files.": "最大 {count} ファイルです。",
  "Unsupported: {files}": "未対応: {files}",
  "Bucket ARN is required.": "バケット ARN は必須です。",
  "Must be a valid S3 bucket ARN.":
    "有効な S3 バケット ARN を指定してください。",
  "S3 prefix must not be blank.":
    "S3 プレフィックスを空にすることはできません。",
  "S3 prefix must not start with a slash.":
    "S3 プレフィックスをスラッシュで始めることはできません。",
  'S3 prefix must not contain "..".':
    "S3 プレフィックスに「..」を含めることはできません。",
  'S3 prefix must not start with "s3://".':
    "S3 プレフィックスを「s3://」で始めることはできません。",
  "S3 prefix contains invalid characters.":
    "S3 プレフィックスに使用できない文字が含まれています。",
  "Fix the errors above.": "上記のエラーを修正してください。",
  "Upload failed. Please try again.":
    "アップロードに失敗しました。もう一度お試しください。",
  "Choose source type": "データソースの種類を選択",
  "Select the type of source you want to connect.":
    "接続するデータソースの種類を選択します。",
  "Source type": "データソースの種類",
  "Connect to an existing AWS Glue Data Catalog database. Covers S3/Iceberg tables, DynamoDB, and Athena-federated JDBC sources.":
    "既存の AWS Glue Data Catalog データベースに接続します。S3/Iceberg テーブル、DynamoDB、Athena フェデレーション JDBC ソースに対応します。",
  "Connect directly to a relational database. Schema is discovered from information_schema. Supported engines: {engines}.":
    "リレーショナルデータベースに直接接続します。information_schema からスキーマを検出します。対応エンジン: {engines}。",
  "Bring your own data source: register an Athena Query Federation SDK connector you built and deployed as a Lambda in your own AWS account. Schema and rows are read through Athena against that connector.":
    "独自データソースを接続します。自分の AWS アカウントに Lambda として構築・デプロイした Athena Query Federation SDK コネクタを登録し、Athena 経由でスキーマと行を読み取ります。",
  "Ingest unstructured documents from an S3 bucket or by uploading files directly.":
    "S3 バケットまたは直接アップロードから非構造化文書を取り込みます。",
  "Configure connection": "接続を設定",
  "Select the Glue Data Catalog database to connect.":
    "接続する Glue Data Catalog データベースを選択します。",
  "Source details": "データソースの詳細",
  "A unique name for this source within the namespace.":
    "名前空間内で一意のデータソース名です。",
  "My Glue Database": "My Glue Database",
  "Catalog ID (AWS account)": "カタログ ID（AWS アカウント）",
  Region: "リージョン",
  "Database name": "データベース名",
  "Choose a Glue Data Catalog database to connect. All tables within the database will be scanned.":
    "接続する Glue Data Catalog データベースを選択します。データベース内のすべてのテーブルがスキャンされます。",
  "Advanced configuration": "詳細設定",
  "Table filter": "テーブルフィルター",
  "Optional Glue expression (a regular expression, e.g. orders|customers) to include specific tables.":
    "対象テーブルを指定する任意の Glue 式（正規表現。例: orders|customers）です。",
  "Table exclude filter": "テーブル除外フィルター",
  "Execution engine": "実行エンジン",
  "How this Glue/Iceberg source's queries run at serve time. Redshift runs them via Redshift Serverless (awsdatacatalog auto-mount) instead of Athena. This does NOT connect to a Redshift database — to query a Redshift cluster's own tables, onboard a JDBC source instead.":
    "この Glue/Iceberg データソースのクエリ実行方式です。Redshift を選ぶと Athena の代わりに Redshift Serverless（awsdatacatalog 自動マウント）で実行します。Redshift データベースへの接続ではありません。Redshift クラスター内のテーブルをクエリする場合は JDBC データソースを登録してください。",
  "Redshift workgroup": "Redshift ワークグループ",
  "The Amazon Redshift Serverless workgroup that executes this source's queries.":
    "このデータソースのクエリを実行する Amazon Redshift Serverless ワークグループです。",
  "Athena DataCatalog name": "Athena DataCatalog 名",
  "Optional. Required for JDBC-backed Glue databases to enable federated queries.":
    "任意。JDBC バックエンドの Glue データベースでフェデレーションクエリを有効にする場合は必須です。",
  "Cross-account role ARN": "クロスアカウントロール ARN",
  "Provide connection details for your JDBC database.":
    "JDBC データベースの接続情報を入力します。",
  "My JDBC Database": "My JDBC Database",
  "Connection settings": "接続設定",
  "Database engine": "データベースエンジン",
  "Select an engine": "エンジンを選択",
  Host: "ホスト",
  Port: "ポート",
  "Credential secret ARN": "認証情報シークレット ARN",
  "AWS Secrets Manager secret containing the database username and password.":
    "データベースのユーザー名とパスワードを含む AWS Secrets Manager シークレットです。",
  "Schema filter": "スキーマフィルター",
  "Schema exclude filter": "スキーマ除外フィルター",
  "Optional glob(s) (* ? [seq]) to include specific schemas. Separate multiple with | or ,.":
    "対象スキーマを指定する任意の glob（* ? [seq]）です。複数指定する場合は | または , で区切ります。",
  "Optional glob(s) (* ? [seq]) to exclude specific schemas, in addition to the engine's system schemas (always excluded). Separate multiple with | or ,.":
    "除外するスキーマを指定する任意の glob（* ? [seq]）です。エンジンのシステムスキーマは常に除外され、それに加えて除外されます。複数指定する場合は | または , で区切ります。",
  "Optional glob(s) (* ? [seq]) to include specific tables. Separate multiple with | or ,.":
    "対象テーブルを指定する任意の glob（* ? [seq]）です。複数指定する場合は | または , で区切ります。",
  "Optional glob(s) (* ? [seq]) to exclude specific tables. Separate multiple with | or ,.":
    "除外するテーブルを指定する任意の glob（* ? [seq]）です。複数指定する場合は | または , で区切ります。",
  "Optional glob(s) (* ? [seq]) to exclude specific tables. Applied after the include filter. Separate multiple with | or ,.":
    "除外するテーブルを指定する任意の glob（* ? [seq]）です。対象フィルターの後に適用されます。複数指定する場合は | または , で区切ります。",
  "Entity classes and topics (optional)":
    "エンティティクラスとトピック（任意）",
  "Entity classes": "エンティティクラス",
  "What the extractor calls each thing it finds — a brand, a policy, a material. Each entity is recorded with its class, and those classes become classes in the ontology.":
    "抽出対象を表すクラス名です（ブランド、ポリシー、素材など）。各エンティティはクラスとともに記録され、そのクラスはオントロジーのクラスになります。",
  "Enter one at a time, or paste several separated by commas. {max} characters each; 15–25 classes works best.":
    "1件ずつ入力するか、カンマ区切りで複数貼り付けます。各 {max} 文字以内、15〜25クラスが推奨です。",
  "{count} of {max} classes": "{max} クラス中 {count} 件",
  "Infer from my documents": "文書から推論",
  "Recommended. Classes are derived from a sample of your documents at ingest.":
    "推奨。取り込み時に文書のサンプルからクラスを抽出します。",
  "Define my own": "自分で定義",
  "Your classes are preferred, and a new one is created when nothing on your list fits. No extra classes are derived from your documents.":
    "指定したクラスを優先し、該当するものがない場合は新しいクラスを作成します。文書から追加クラスは抽出しません。",
  "e.g. Loss Ratio, Claim Handler": "例: 損害率、保険金請求担当者",
  "Entity class labels": "エンティティクラスのラベル",
  Topics: "トピック",
  "What a passage is about, rather than what a thing is. Topics group related passages together and drive topic-based retrieval.":
    "対象物の種類ではなく、文章が何について述べているかを表します。関連する文章をまとめ、トピック検索に使用します。",
  "Enter one at a time, or paste several separated by commas. Phrases are fine, and your capitalisation is kept. {max} characters each.":
    "1件ずつ入力するか、カンマ区切りで複数貼り付けます。語句も使用でき、大文字・小文字は保持されます。各 {max} 文字以内です。",
  "{count} of {max} topics": "{max} トピック中 {count} 件",
  Automatic: "自動",
  "Recommended. Topics are extracted from your documents.":
    "推奨。文書からトピックを抽出します。",
  "Topics are still extracted from your documents; your names are used where one matches. Expect topics beyond your list.":
    "トピックは引き続き文書から抽出され、指定名と一致する場合にその名前を使用します。指定外のトピックも作成されます。",
  "e.g. Black Tie Gala, Quiet Luxury":
    "例: ブラックタイ・ガラ、クワイエット・ラグジュアリー",
  "Preferred topic names": "優先トピック名",
  "Enter a label.": "ラベルを入力してください。",
  "Labels must be {max} characters or fewer.":
    "ラベルは {max} 文字以内で入力してください。",
  "You can add at most {max} labels.":
    "ラベルは最大 {max} 個まで追加できます。",
  '"{label}" duplicates a label you have already added.':
    "「{label}」はすでに追加したラベルと重複しています。",
  "Enter a topic name.": "トピック名を入力してください。",
  "Topic names must be {max} characters or fewer.":
    "トピック名は {max} 文字以内で入力してください。",
  "You can add at most {max} topics.":
    "トピックは最大 {max} 個まで追加できます。",
  '"{topic}" duplicates a topic you have already added.':
    "「{topic}」はすでに追加したトピックと重複しています。",
  "{count} classes. Long lists measurably reduce how closely the extractor follows them.":
    "{count} クラスあります。長いリストでは抽出時の追従精度が低下します。",
  "“{typed}” as “{stored}”": "「{typed}」を「{stored}」として",
  "Extraction will record {items}.": "抽出時に {items} 記録します。",
  ", and {count} more": "、ほか {count} 件",
  "Extraction will record {items}{more}.":
    "抽出時に {items}{more} 記録します。",
  Warehouse: "ウェアハウス",
  "Snowflake virtual warehouse for discovery queries.":
    "検出クエリに使う Snowflake 仮想ウェアハウスです。",
  Role: "ロール",
  "Optional Snowflake RBAC role to assume.":
    "引き受ける任意の Snowflake RBAC ロールです。",
  "Point at the Athena Query Federation connector you deployed.":
    "デプロイ済みの Athena Query Federation コネクタを指定します。",
  Connector: "コネクタ",
  "Connector function ARN": "コネクタ関数 ARN",
  "The connector Lambda. It serves both metadata and record requests. It must live in the same AWS Region as Context Ontology Accelerator; a connector in another Region is rejected, because Athena can only invoke a data source connector co-located with the query.":
    "メタデータとレコードの両方のリクエストを処理するコネクタ Lambda です。Athena はクエリと同じリージョンにあるデータソースコネクタだけを呼び出せるため、Context Ontology Accelerator と同じ AWS リージョンに配置してください。",
  "The single database inside the connector's catalog that this source exposes. A connector serving several databases is onboarded once per database.":
    "このデータソースが公開するコネクタカタログ内の単一データベースです。複数データベースを提供するコネクタは、データベースごとに登録します。",
  "Configure source": "データソースを設定",
  "Upload files or connect an S3 bucket.":
    "ファイルをアップロードするか S3 バケットに接続します。",
  "Upload files": "ファイルをアップロード",
  Files: "ファイル",
  "PDF, DOCX, TXT, or Markdown. Maximum 100 files.":
    "PDF、DOCX、TXT、Markdown。最大 100 ファイル。",
  "Uploading files": "ファイルをアップロード中",
  "Uploading {count} file(s)…": "{count} ファイルをアップロード中…",
  "Triggering ingestion…": "取り込みを開始中…",
  "S3 bucket": "S3 バケット",
  "Source bucket ARN": "ソースバケット ARN",
  "S3 prefixes": "S3 プレフィックス",
  "Leave blank to ingest the entire bucket.":
    "バケット全体を取り込む場合は空欄にします。",
  "S3 prefix {number}": "S3 プレフィックス {number}",
  "Remove prefix": "プレフィックスを削除",
  "Add prefix": "プレフィックスを追加",
  "Cross-account access (optional)": "クロスアカウントアクセス（任意）",
  "Role ARN": "ロール ARN",
  "Advanced options": "詳細オプション",
  "Chunk size": "チャンクサイズ",
  "How much text goes into each unit that is extracted and embedded. A larger chunk keeps a full table row and its header together; raise it for CJK or dense, tabular documents.":
    "抽出と埋め込みを行う 1 単位に入れるテキストの量です。チャンクを大きくすると、表の 1 行とその見出しが同じチャンクに収まります。日本語などの CJK の文書や、表の多い文書では大きくしてください。",
  "Default (256 tokens)": "既定（256 トークン）",
  "Suits prose.": "文章が中心の文書に向いています。",
  "Large, for tabular or CJK text (1024 tokens)":
    "大（表や CJK のテキスト向け、1024 トークン）",
  "Keeps a full table row and its header in one chunk.":
    "表の 1 行とその見出しを 1 つのチャンクに収めます。",
  Custom: "カスタム",
  "Set the chunk size and overlap in tokens.":
    "チャンクサイズとオーバーラップをトークン数で指定します。",
  "Chunk size (tokens)": "チャンクサイズ（トークン）",
  "A value in the question was masked by the privacy filter, so the SQL was not run.":
    "質問内の値がプライバシーフィルターでマスクされたため、SQL を実行しませんでした。",
  "A whole number from 1 to {max}.": "1〜{max} の整数です。",
  "Chunk overlap (tokens)": "チャンクのオーバーラップ（トークン）",
  "Default (25 tokens)": "既定（25 トークン）",
  "Optional. Leave empty to use {overlap}. Must be smaller than the chunk size.":
    "任意です。空欄のときは {overlap} を使います。チャンクサイズより小さくしてください。",
  "Enter a whole number from 1 to {max}.":
    "1〜{max} の整数を入力してください。",
  "Enter a whole number from 1 to {max}, or leave it empty.":
    "1〜{max} の整数を入力するか、空欄にしてください。",
  "Must be larger than the overlap ({overlap} tokens).":
    "オーバーラップ（{overlap} トークン）より大きくしてください。",
  "PDF text extraction": "PDF のテキスト抽出",
  "Text layer only (default)": "テキスト層のみ（既定）",
  "Cheapest. No charge per page.":
    "最も安価です。ページごとの料金はかかりません。",
  "Reads the text a PDF already carries. Free, but a dimension drawing yields bare numbers with no indication of what they measure, and a drawing-heavy page may yield nothing at all.":
    "PDF がもともと持っているテキストを読み取ります。料金はかかりませんが、寸法図からは何を測った値か分からない数字だけが取れ、図の多いページからは何も取れないことがあります。",
  "LLM reads every page": "LLM が全ページを読み取る",
  "Charged for every page.": "すべてのページに料金がかかります。",
  "Renders every page and has a multimodal model read it, so spec tables and dimension callouts come back as labelled facts. Most thorough and most expensive — every page is billed.":
    "全ページを画像にしてマルチモーダルモデルに読ませるので、仕様表や寸法の注記がラベル付きの事実として取れます。最も詳しく、最も高価です — すべてのページに料金がかかります。",
  "Text layer only": "テキスト層のみ",
  "LLM reads every page (billed per page)":
    "LLM が全ページを読み取る（ページごとに課金）",
  "Tracks document versions in Neptune.":
    "Neptune で文書のバージョンを追跡します。",
  "Enable versioning": "バージョン管理を有効化",
  "Deletes previous versions after re-ingestion.":
    "再取り込み後に以前のバージョンを削除します。",
  "Delete previous versions on re-ingestion":
    "再取り込み時に以前のバージョンを削除",
  "Configure enrichment": "エンリッチメントを設定",
  "Choose AI enrichment features.": "AI エンリッチメント機能を選択します。",
  "Metadata enrichment": "メタデータエンリッチメント",
  "When disabled, only technical metadata is captured during the scan. AI-generated descriptions, synonyms, glossary terms, and tags are skipped.":
    "無効にすると、スキャンでは技術メタデータだけを取得し、AI による説明、同義語、用語集の用語、タグの生成を省略します。",
  "Enable AI metadata enrichment": "AI メタデータエンリッチメントを有効化",
  "Auto-generate descriptions": "説明を自動生成",
  "Generate business-friendly descriptions for tables and columns":
    "テーブルと列に業務向けの説明を生成",
  "1–2 sentence business-friendly description per table and column. Tagged AI_GENERATED.":
    "テーブルと列ごとに 1〜2 文の業務向け説明を生成します。AI_GENERATED タグが付きます。",
  "Generate synonyms": "同義語を生成",
  "Generate business-language alternatives for tables and columns":
    "テーブルと列に業務用語の別名を生成",
  "2–5 business-language alternatives per table and column.":
    "テーブルと列ごとに 2〜5 件の業務用語の別名を生成します。",
  "Generate glossary terms": "用語集の用語を生成",
  "Map tables and columns to business domain concepts":
    "テーブルと列を業務ドメインの概念に対応付け",
  '1–3 business domain concepts (e.g., "Order Management", "Revenue").':
    "1〜3 件の業務ドメイン概念（例: 「注文管理」「売上」）。",
  "Constraint discovery": "制約を検出",
  "Enable AI-assisted cross-table relationship inference":
    "AI を利用したテーブル間関係の推論を有効化",
  "AI-inferred relationships are tagged as AI_INFERRED and require steward review before promotion.":
    "AI が推論した関係には AI_INFERRED タグが付き、昇格前にデータスチュワードのレビューが必要です。",
  "Review and connect": "確認して接続",
  "Review your configuration before connecting.":
    "接続前に設定内容を確認します。",
  Category: "カテゴリ",
  Connection: "接続",
  "Catalog ID": "カタログ ID",
  Engine: "エンジン",
  Authentication: "認証",
  Mode: "モード",
  "File upload": "ファイルアップロード",
  "Bucket ARN": "バケット ARN",
  "{count} file(s)": "{count} ファイル",
  "Enrichment settings": "エンリッチメント設定",
  Enabled: "有効",
  Disabled: "無効",
  "What happens next": "次の処理",
  "Context Ontology Accelerator will start the scan and enrichment pipeline. The data source status changes to Scanning while technical metadata is discovered, then to Enriching while AI generates business descriptions, synonyms, glossary terms, and tags. Once complete, the status changes to Pending review — you will be notified to review and approve the enriched metadata before it is used for ontology induction.":
    "Context Ontology Accelerator がスキャンとエンリッチメントのパイプラインを開始します。技術メタデータの検出中は「スキャン中」、AI が業務説明、同義語、用語集の用語、タグを生成している間は「エンリッチ中」になります。完了すると「レビュー待ち」になり、オントロジー誘導に使われる前に内容を確認して承認できます。",
  "Context Ontology Accelerator will scan the source and discover technical metadata only. AI metadata enrichment is disabled, so no business descriptions, synonyms, glossary terms, or tags will be generated. The status changes to Scanning, then directly to Pending review for steward approval.":
    "Context Ontology Accelerator はデータソースをスキャンして技術メタデータだけを検出します。AI メタデータエンリッチメントは無効なので、業務説明、同義語、用語集の用語、タグは生成されません。ステータスは「スキャン中」からデータスチュワード承認用の「レビュー待ち」に直接変わります。",
  "Upload failed": "アップロード失敗",
  "Failed to connect source": "データソースに接続できませんでした",
  "(none)": "（なし）",
  "Re-scan triggered.": "再スキャンを開始しました。",
  "Reject source": "データソースを却下",
  "Retry approve source": "データソースの承認を再試行",
  "Approve source": "データソースを承認",
  "Re-scan": "再スキャン",
  "Back to sources": "データソース一覧に戻る",
  "Failed to start re-scan": "再スキャンを開始できませんでした",
  "Bulk approval failed": "一括承認に失敗しました",
  "Bulk rejection failed": "一括却下に失敗しました",
  Processing: "処理中",
  Error: "エラー",
  "Scan completed, but metadata is incomplete":
    "スキャンは完了しましたが、メタデータが不完全です",
  "Metadata may be stale": "メタデータが古い可能性があります",
  "Re-scan ready for review": "再スキャンのレビュー準備ができました",
  "Source summary": "データソースの概要",
  "Tables discovered": "検出済みテーブル",
  "Tables approved": "承認済みテーブル",
  "Last scan": "最終スキャン",
  "Source ID": "データソース ID",
  "Tables ({count})": "テーブル（{count}）",
  Columns: "列",
  Enriched: "エンリッチ済み",
  "Review status": "レビューステータス",
  // Foreign-key / relationship review table. The review state itself
  // (PENDING_REVIEW / APPROVED / REJECTED) is a service enum rendered verbatim,
  // so only the column headings and the steward's two actions are translated.
  Review: "レビュー",
  Approve: "承認",
  "cross-source": "ソース間",
  "Foreign keys & relationships": "外部キーとリレーションシップ",
  New: "新規",
  "Pending deletion": "削除待ち",
  "Not queryable": "クエリ不可",
  "This table is not queryable": "このテーブルはクエリできません",
  "The data source rejected a table or column name in the generated query. Names with non-ASCII characters, punctuation, or spaces cannot be queried through this source.":
    "データソースが、生成されたクエリ内のテーブル名または列名を拒否しました。ASCII 以外の文字、記号、空白を含む名前は、このソースではクエリできません。",
  Keep: "保持",
  "Find tables": "テーブルを検索",
  "Filter tables": "テーブルをフィルター",
  "Reject selected": "選択項目を却下",
  "Approve selected": "選択項目を承認",
  "Tables will appear here once the scan completes.":
    "スキャンが完了すると、ここにテーブルが表示されます。",
  "Scan has not started yet.": "スキャンはまだ開始されていません。",
  "No tables discovered.": "テーブルが検出されませんでした。",
  "Scan history": "スキャン履歴",
  Auth: "認証",
  Versioning: "バージョン管理",
  "Delete previous versions": "以前のバージョンを削除",
  "Failed to delete source": "データソースを削除できませんでした",
  "Delete document source": "文書データソースを削除",
  "Delete data source": "データソースを削除",
  "Discard the open re-scan review?":
    "進行中の再スキャンレビューを破棄しますか？",
  "Discard and re-scan": "破棄して再スキャン",
  "Source catalog": "ソースカタログ",
  "3rd-party catalog": "サードパーティカタログ",
  "Steward-edited": "スチュワード編集",
  "Steward-specified": "スチュワード指定",
  "AI-generated": "AI 生成",
  "This description came from a non-AI source, but tags, synonyms, and glossary terms may still be AI-generated.":
    "この説明は AI 以外のソースから取得されていますが、タグ、同義語、用語集の用語は AI によって生成された可能性があります。",
  "AI-enriched hint": "AI エンリッチメントの補足",
  Added: "追加",
  Removed: "削除",
  Changed: "変更",
  "{count} table-level change": "テーブルレベルの変更 {count} 件",
  "{count} table-level changes": "テーブルレベルの変更 {count} 件",
  "{count} column change": "列の変更 {count} 件",
  "{count} column changes": "列の変更 {count} 件",
  "{tableCount}, {columnCount}": "{tableCount}、{columnCount}",
  "Changes since last approved scan": "前回の承認済みスキャンからの変更",
  "Table-level changes": "テーブルレベルの変更",
  "Column changes": "列の変更",
  "Column changes since last approved scan":
    "前回の承認済みスキャンからの列の変更",
  "New table": "新しいテーブル",
  "This table was discovered during the latest re-scan and did not exist in the last approved scan. There is no before/after to compare — review its generated metadata below and approve to add it.":
    "このテーブルは最新の再スキャンで検出され、前回の承認済みスキャンには存在しませんでした。比較対象となる以前の状態はありません。以下の生成済みメタデータを確認し、追加する場合は承認してください。",
  "Dropped table": "削除対象のテーブル",
  'This table was not found in the source during the latest re-scan. It will be deleted when you approve the re-scan — use "Keep table" above to retain it if the source removal was unintended (e.g. a partial scan or a changed filter).':
    "このテーブルは最新の再スキャンでデータソースに見つかりませんでした。再スキャンを承認すると削除されます。意図しない除外（部分スキャンやフィルター変更など）の場合は、上の「テーブルを保持」を使用してください。",
  'Keeping column "{name}". Approving the re-scan will no longer drop it.':
    "列「{name}」を保持します。再スキャンを承認しても削除されません。",
  "Keeping this table. Approving the re-scan will no longer delete it.":
    "このテーブルを保持します。再スキャンを承認しても削除されません。",
  Column: "列",
  References: "参照先",
  Confidence: "信頼度",
  "Data type": "データ型",
  Glossary: "用語集",
  "Glossary terms": "用語集の用語",
  Tags: "タグ",
  "Sample values": "サンプル値",
  Nullable: "NULL 許容",
  "Description source": "説明のソース",
  "No columns found.": "列が見つかりません。",
  "No columns match the filter.": "フィルターに一致する列がありません。",
  "Failed to load table": "テーブルを読み込めませんでした",
  "Approved {count} column.": "{count} 列を承認しました。",
  "Approved {count} columns.": "{count} 列を承認しました。",
  "Rejected {count} column.": "{count} 列を却下しました。",
  "Rejected {count} columns.": "{count} 列を却下しました。",
  "Approved {succeeded} of {total} column; {failed} failed.":
    "{total} 列中 {succeeded} 列を承認し、{failed} 列が失敗しました。",
  "Approved {succeeded} of {total} columns; {failed} failed.":
    "{total} 列中 {succeeded} 列を承認し、{failed} 列が失敗しました。",
  "Rejected {succeeded} of {total} column; {failed} failed.":
    "{total} 列中 {succeeded} 列を却下し、{failed} 列が失敗しました。",
  "Rejected {succeeded} of {total} columns; {failed} failed.":
    "{total} 列中 {succeeded} 列を却下し、{failed} 列が失敗しました。",
  "Table and all columns approved.": "テーブルとすべての列を承認しました。",
  "Table and all columns rejected.": "テーブルとすべての列を却下しました。",
  'Updated column "{name}".': "列「{name}」を更新しました。",
  "Table metadata updated.": "テーブルメタデータを更新しました。",
  "Keys & relationships updated.": "キーとリレーションシップを更新しました。",
  Back: "戻る",
  "Keep table": "テーブルを保持",
  "Reject table & all columns": "テーブルとすべての列を却下",
  "Approve table & all columns": "テーブルとすべての列を承認",
  "Table metadata": "テーブルメタデータ",
  "Table ID": "テーブル ID",
  Format: "形式",
  Location: "場所",
  "Edit keys": "キーを編集",
  "Keys & relationships": "キーとリレーションシップ",
  "Primary key": "主キー",
  "Foreign keys": "外部キー",
  "No foreign key relationships detected.":
    "外部キーのリレーションシップは検出されませんでした。",
  "{count} column pending review": "レビュー待ちの列が {count} 件あります",
  "{count} columns pending review": "レビュー待ちの列が {count} 件あります",
  "AI enrichment produced descriptions, synonyms, and glossary mappings for these columns. Review or edit them before approving.":
    "AI エンリッチメントによって、これらの列の説明、同義語、用語集の対応付けが生成されました。承認前に確認または編集してください。",
  "Find columns": "列を検索",
  "Filter columns": "列をフィルター",
  "Filter by review status": "レビューステータスでフィルター",
  "No columns discovered yet.": "列はまだ検出されていません。",
  "Column metadata": "列メタデータ",
  "Column selection": "列の選択",
  "{count} columns selected": "{count} 列を選択中",
  "Remove {value}": "{value} を削除",
  "Edit table: {name}": "テーブルを編集: {name}",
  "Edit column: {name}": "列を編集: {name}",
  "Edit keys: {name}": "キーを編集: {name}",
  "Press Enter to add.": "Enter キーで追加します。",
  "e.g. customers_table": "例: customers_table",
  "e.g. customer_id": "例: customer_id",
  "e.g. Customer": "例: Customer",
  "e.g. pii": "例: pii",
  "Save & approve": "保存して承認",
  "Failed to save keys": "キーを保存できませんでした",
  "Primary key columns": "主キー列",
  "Steward-specified keys override discovered ones.":
    "スチュワードが指定したキーは検出済みのキーより優先されます。",
  "Select primary key columns": "主キー列を選択",
  "Add foreign key": "外部キーを追加",
  "No foreign keys.": "外部キーはありません。",
  "Target table": "参照先テーブル",
  "Target column": "参照先列",
  "No tables found.": "テーブルが見つかりません。",
  "No tables match the filter.": "フィルターに一致するテーブルがありません。",
  "Failed to load source": "データソースを読み込めませんでした",
  "Bulk approve started. Status will update when complete.":
    "一括承認を開始しました。完了するとステータスが更新されます。",
  "Bulk reject started. Status will update when complete.":
    "一括却下を開始しました。完了するとステータスが更新されます。",
  "{count} table(s) approved.": "{count} 件のテーブルを承認しました。",
  "{count} table(s) rejected.": "{count} 件のテーブルを却下しました。",
  "{succeeded} of {total} table(s) approved. {failed} failed.":
    "{total} 件中 {succeeded} 件のテーブルを承認し、{failed} 件が失敗しました。",
  "{succeeded} of {total} table(s) rejected. {failed} failed.":
    "{total} 件中 {succeeded} 件のテーブルを却下し、{failed} 件が失敗しました。",
  'Keeping "{name}". Approving the re-scan will no longer delete it.':
    "「{name}」を保持します。再スキャンを承認しても削除されません。",
  "Discards this re-scan: restores changed tables to their last approved version, removes newly-added tables, and returns the source to Approved.":
    "この再スキャンを破棄します。変更されたテーブルを前回の承認済みバージョンに戻し、新しく追加されたテーブルを削除して、データソースを承認済みに戻します。",
  "Marks all pending tables and columns in this source as rejected. Already-approved or already-rejected items are not affected.":
    "このデータソースのレビュー待ちのテーブルと列をすべて却下します。承認済みまたは却下済みの項目には影響しません。",
  "Approves the re-scan's changes and deletes the tables and columns it found were removed from the source. Already-rejected items are not affected.":
    "再スキャンの変更を承認し、データソースから削除されたと判断されたテーブルと列を削除します。却下済みの項目には影響しません。",
  "Retries approving all pending tables and columns in this source. Already-rejected items are not affected.":
    "このデータソースのレビュー待ちのテーブルと列をすべて再度承認します。却下済みの項目には影響しません。",
  "Approves all pending tables and columns in this source, making them queryable. Already-rejected items are not affected.":
    "このデータソースのレビュー待ちのテーブルと列をすべて承認し、クエリ可能にします。却下済みの項目には影響しません。",
  'The background worker encountered an error. You can retry by clicking "Retry approve source".':
    "バックグラウンドワーカーでエラーが発生しました。「データソースの承認を再試行」をクリックして再試行できます。",
  'The background worker encountered an error. You can retry by clicking "Reject source".':
    "バックグラウンドワーカーでエラーが発生しました。「データソースを却下」をクリックして再試行できます。",
  "Bulk approval is in progress. This page will update automatically.":
    "一括承認を処理中です。このページは自動的に更新されます。",
  "Bulk rejection is in progress. This page will update automatically.":
    "一括却下を処理中です。このページは自動的に更新されます。",
  "The last scan succeeded but could not read {failedTables} it listed, so those tables are not in this source yet, and AI-generated descriptions of the other tables were produced without them. Review and approve the tables below as usual. Once the missing tables are readable, re-scan the approved source: the re-scan adds them for review.":
    "前回のスキャンは成功しましたが、一覧に含まれるテーブルのうち {failedTables} を読み込めなかったため、これらのテーブルはまだこのデータソースに含まれていません。他のテーブルの AI 生成の説明も、これらのテーブルを含まずに生成されています。以下のテーブルは通常どおりレビューして承認してください。不足しているテーブルを読み取れるようになったら、承認済みのデータソースを再スキャンしてください。再スキャンでそれらのテーブルがレビュー対象として追加されます。",
  "1 of the tables": "1 件",
  "{count} of the tables": "{count} 件",
  "Affected tables ({shown} of {total} shown):":
    "影響を受けたテーブル（{total} 件中 {shown} 件を表示）:",
  "Affected tables:": "影響を受けたテーブル:",
  "This source was last scanned more than 30 days ago. The underlying schema may have changed since approval. Consider refreshing the source to ensure ontology induction uses up-to-date metadata.":
    "このデータソースの最終スキャンから 30 日以上経過しています。承認後に基盤スキーマが変更された可能性があります。最新のメタデータを使ってオントロジー誘導を行うため、データソースの再スキャンを検討してください。",
  "This source was re-scanned. New and changed tables and columns are marked Pending review — edit and approve them just like a first scan. Items the re-scan no longer found in the source are marked Pending deletion; approving the source deletes them. If a removal looks wrong (for example a partial scan or a changed include/exclude filter), use Keep to retain the table or column.":
    "このデータソースは再スキャンされました。新規または変更されたテーブルと列は「レビュー待ち」と表示されます。初回スキャンと同様に編集して承認してください。再スキャンで見つからなかった項目は「削除待ち」と表示され、データソースを承認すると削除されます。部分スキャンや対象フィルターの変更などで削除が不適切に見える場合は、「保持」を使ってテーブルまたは列を残してください。",
  "1 table could not be loaded due to a data issue. The list below may be incomplete.":
    "データの問題により 1 件のテーブルを読み込めませんでした。以下の一覧は不完全な可能性があります。",
  "{count} tables could not be loaded due to data issues. The list below may be incomplete.":
    "データの問題により {count} 件のテーブルを読み込めませんでした。以下の一覧は不完全な可能性があります。",
  "{count} column pending deletion": "削除待ちの列が {count} 件あります",
  "{count} columns pending deletion": "削除待ちの列が {count} 件あります",
  Overview: "概要",
  "S3 Prefixes": "S3 プレフィックス",
  "— (entire bucket)": "—（バケット全体）",
  "Source Bucket ARN": "ソースバケット ARN",
  "Cross-account Role": "クロスアカウントロール",
  "Last Updated": "最終更新",
  "Ingestion Statistics": "取り込み統計",
  "Total Files": "ファイル総数",
  Skipped: "スキップ",
  Errored: "エラー",
  "Documents Processed": "処理済みドキュメント",
  "Text Chunks AI Processed": "AI 処理済みテキストチャンク",
  "Text Chunks Embeddings": "埋め込み済みテキストチャンク",
  "Text Chunks Added To Graph": "グラフ追加済みテキストチャンク",
  "File Issues": "ファイルの問題",
  Filename: "ファイル名",
  Reason: "理由",
  "Permanently delete {name}? This will remove all associated files from S3, the DynamoDB record, and the knowledge graph data from Neptune and OpenSearch.":
    "{name} を完全に削除しますか？S3 の関連ファイル、DynamoDB レコード、Neptune と OpenSearch のナレッジグラフデータがすべて削除されます。",
  "Permanently delete {name}? This will remove all associated data.":
    "{name} を完全に削除しますか？関連データがすべて削除されます。",
  " has a re-scan waiting for your review. A new re-scan compares the database against the last version you approved, so anything you already approved, rejected, or edited inside this review is discarded.":
    " にはレビュー待ちの再スキャンがあります。新しい再スキャンはデータベースを前回承認したバージョンと比較するため、現在のレビューで承認、却下、編集した内容は破棄されます。",
  "Your approved tables and columns are not affected. To keep the decisions you have made in this review instead, cancel and finish reviewing it first.":
    "すでに承認済みのテーブルと列には影響しません。このレビューで行った判断を保持する場合は、キャンセルして先にレビューを完了してください。",
  "Error: {message}": "エラー: {message}",
  "The scan did not complete. Use Re-scan to try again.":
    "スキャンが完了しませんでした。「再スキャン」で再試行してください。",
  "The most recent scan did not complete. Use Re-scan to try again.":
    "直近のスキャンが完了しませんでした。「再スキャン」で再試行してください。",
  Stop: "停止",
  "Retry stop": "停止を再試行",
  "Stop ingestion": "取り込みを停止",
  "Stop accepted. The data this run wrote is being removed.":
    "停止を受け付けました。この実行が書き込んだデータを削除しています。",
  "The ingestion changed since this page loaded":
    "このページを読み込んだ後に取り込みが変わりました",
  "Refresh source": "データソースを再読み込み",
  "The ingestion you asked to stop is no longer the current one, so nothing was stopped. Refresh the source to see its current status, then stop again if it is still running.":
    "停止しようとした取り込みはすでに現在の取り込みではないため、何も停止していません。データソースを再読み込みして現在の状態を確かめ、まだ実行中なら改めて停止してください。",
  "Failed to stop ingestion": "取り込みを停止できませんでした",
  "Stopping ingestion": "取り込みを停止中",
  "The ingestion was stopped and the data the stopped run wrote is being removed. Answers do not use its passages. This page will update automatically. If it stays like this for more than an hour, use Retry stop.":
    "取り込みを停止し、停止した実行が書き込んだデータを削除しています。この実行の文章は回答に使われません。このページは自動で更新されます。1 時間を過ぎてもこの状態のままなら、「停止を再試行」を使ってください。",
  "Retry the stop?": "停止を再試行しますか？",
  "Restart the removal?": "削除をやり直しますか？",
  "Stop this ingestion?": "この取り込みを停止しますか？",
  "The partial data of the stopped ingestion of {name} could not be removed. Retrying removes it again.":
    "{name} の停止した取り込みが途中まで書き込んだデータを削除できませんでした。再試行すると、もう一度削除します。",
  "The partial data of the stopped ingestion of {name} is still being removed. Restarting is safe: a removal that is still running is not started twice, and one that ended without reporting back is started again.":
    "{name} の停止した取り込みが途中まで書き込んだデータを削除しています。やり直しても問題ありません。実行中の削除が二重に始まることはなく、結果を報告せずに終わった削除はもう一度始まります。",
  "Stop the running ingestion of {name}? The partial data this run has written so far is removed.":
    "{name} の実行中の取り込みを停止しますか？この実行がここまでに書き込んだデータは削除されます。",
  "Data from earlier completed ingestions is kept. To ingest again after the stop finishes, use Re-scan, which starts from the beginning.":
    "以前に完了した取り込みのデータは残ります。停止が終わった後にもう一度取り込むには「再スキャン」を使ってください。最初から取り込み直します。",
  "This source deletes its previous versions near the end of each ingestion. A stop that lands during that delete can leave some documents of the last completed ingestion missing; re-scan to rebuild them.":
    "このデータソースは、取り込みの終わり近くで以前のバージョンを削除します。その削除の最中に停止すると、直近に完了した取り込みの文書の一部が失われることがあります。その場合は再スキャンして作り直してください。",
  "Scan in progress": "スキャン処理中",
  "The scan or enrichment pipeline is still running.":
    "スキャンまたはエンリッチメントのパイプラインを実行中です。",
  "Scan cancelled": "スキャン中止",
  "The scan was cancelled.": "スキャンは中止されました。",
  "Scan completed": "スキャン完了",
  "Scanned {count} table.": "{count} 件のテーブルをスキャンしました。",
  "Scanned {count} tables.": "{count} 件のテーブルをスキャンしました。",
  "Re-scan approved": "再スキャンを承認",
  "Re-scan rejected": "再スキャンを却下",
  "Source approved": "データソースを承認",
  "Source rejected": "データソースを却下",
  "{count} table approved.": "{count} 件のテーブルを承認しました。",
  "{count} tables approved.": "{count} 件のテーブルを承認しました。",
  "Re-scan discarded; the previously approved tables were kept.":
    "再スキャンを破棄し、以前に承認されたテーブルを保持しました。",
  "Source rejected; no tables were published.":
    "データソースを却下し、テーブルは公開されませんでした。",
  "Source registered": "データソース登録",
  "Source created and queued for initial scan.":
    "データソースを作成し、初回スキャンのキューに追加しました。",
  "{scanned} {count} table could not be read and was skipped.":
    "{scanned} {count} 件のテーブルを読み取れなかったためスキップしました。",
  "{scanned} {count} tables could not be read and were skipped.":
    "{scanned} {count} 件のテーブルを読み取れなかったためスキップしました。",
  "All tables approved": "すべてのテーブルを承認",
  "{approved} of {discovered} tables approved.":
    "{discovered} 件中 {approved} 件のテーブルを承認しました。",
  "Deletion in progress": "削除処理中",
  "The source and all associated data are being removed.":
    "データソースと関連データを削除しています。",
  Time: "時刻",
  Details: "詳細",
  Activity: "アクティビティ",
  "No activity yet.": "アクティビティはまだありません。",
  "{count} tables": "{count} 件のテーブル",
  "Failed to load data sources": "データソースを読み込めませんでした",
  "Failed to load foundational ontologies":
    "基盤オントロジーを読み込めませんでした",
  "Induction failed": "誘導に失敗しました",
  "An induction is already in progress or a proposal is awaiting review for this namespace. Finish reviewing it before starting a new one.":
    "この名前空間では誘導を実行中か、提案がレビュー待ちです。新しい誘導を開始する前にレビューを完了してください。",
  "Induce an ontology from your approved sources, review the proposal, then accept it to publish.":
    "承認済みのデータソースからオントロジーを誘導し、提案をレビューして承認すると公開されます。",
  "Open Explorer": "エクスプローラーを開く",
  "An induction is already in progress or a proposal is awaiting review. Finish reviewing it before starting a new one.":
    "誘導を実行中か、提案がレビュー待ちです。新しい誘導を開始する前にレビューを完了してください。",
  "Start induction": "誘導を開始",
  "Induction in progress": "誘導を実行中",
  "You'll be redirected to the new proposal as soon as it's ready.":
    "新しい提案の準備ができ次第、自動的に移動します。",
  "Datasource already inducted": "データソースは誘導済みです",
  "This selection has the same structure as an existing accepted proposal, so no new proposal was created. An accepted proposal can't be edited. To induce again with updated metadata, delete the ontology and induce again (this also removes the classes other sources accepted into it, retires its versions and discards its Ontology designer edits; nothing is served in its place until the new proposal is accepted and deployed), or induce into a new namespace.":
    "この選択内容は承認済みの既存提案と同じ構造のため、新しい提案は作成されませんでした。承認済みの提案は編集できません。更新したメタデータで誘導し直すには、オントロジーを削除してから再度誘導するか（他のソースがこのオントロジーに承認したクラスも削除され、そのバージョンは廃止され、オントロジーデザイナーでの編集も破棄されます。新しい提案を承認してデプロイするまで、代わりに提供されるものはありません）、新しい名前空間で誘導してください。",
  "View existing proposal": "既存の提案を表示",
  "Could not load data sources": "データソースを読み込めませんでした",
  "Induce Ontology": "オントロジーを誘導",
  Strategy: "戦略",
  "Induction strategies": "誘導戦略",
  "Table to Ontology — Maps each database table to an OWL class and columns to properties. Fast, deterministic, and cost-effective. Best for structured relational schemas where the table/column names are meaningful.":
    "テーブルからオントロジー — データベースの各テーブルを OWL クラスに、列をプロパティに対応付けます。高速かつ決定的で、コスト効率に優れます。テーブル名や列名に意味がある構造化リレーショナルスキーマに適しています。",
  "Unstructured (Lexical Graph) — Extracts concepts and relationships from document sources (PDFs, text) using NLP and builds a lexical knowledge graph. Exclusively for document sources. Supports grounding against loaded ontologies.":
    "非構造化（語彙グラフ）— NLP を使って文書データソース（PDF、テキスト）から概念と関係を抽出し、語彙ナレッジグラフを構築します。文書データソース専用で、読み込み済みオントロジーへのグラウンディングに対応します。",
  "Determines how the ontology is constructed from your data.":
    "データからオントロジーを構築する方法を指定します。",
  "Table to Ontology": "テーブルからオントロジー",
  "Unstructured (Lexical Graph)": "非構造化（語彙グラフ）",
  "Bridge documents to tables": "文書からテーブルへのブリッジ",
  "Bridge documents to tables — Reads what your documents say about each table and column and proposes definitions for them, so SQL generation knows what a column means. Runs on the accepted ontology after both a table and a document induction; the result is a proposal to review like any other.":
    "文書からテーブルへのブリッジ — 各テーブルと列について文書に書かれている内容を読み取り、その定義を提案します。これにより SQL 生成が列の意味を把握できます。テーブルと文書の両方の誘導を承認した後、承認済みオントロジーに対して実行します。結果は他と同様にレビューする提案になります。",
  "Proposes table and column definitions from what the documents say. Needs an accepted table and document induction.":
    "文書の内容からテーブルと列の定義を提案します。承認済みのテーブル誘導と文書誘導が必要です。",
  "The bridge runs on this namespace's accepted ontology: it needs an accepted table induction and an accepted document induction. It reads no source selection. When it finishes, its proposal opens for review; nothing changes until you accept it.":
    "ブリッジはこの名前空間の承認済みオントロジーに対して実行されます。承認済みのテーブル誘導と文書誘導が必要です。データソースの選択は使用しません。完了すると提案がレビュー用に開きます。承認するまで何も変更されません。",
  "Maps relational tables → OWL classes, columns → properties. Best for structured databases.":
    "リレーショナルテーブルを OWL クラス、列をプロパティに対応付けます。構造化データベースに適しています。",
  "Extracts concepts from document sources via NLP and builds a lexical knowledge graph. Exclusively for document sources.":
    "NLP を使って文書データソースから概念を抽出し、語彙ナレッジグラフを構築します。文書データソース専用です。",
  "Data sources": "データソース",
  "Select one or more document sources to induce from.":
    "誘導に使用する文書データソースを 1 つ以上選択します。",
  "Select one or more connected database sources to induce from.":
    "誘導に使用する接続済みデータベースソースを 1 つ以上選択します。",
  "Select data sources": "データソースを選択",
  "Grounding ontologies (optional)": "グラウンディング先オントロジー（任意）",
  "What is grounding?": "グラウンディングとは",
  "Grounding aligns your induced ontology against existing well-known ontologies. Instead of creating novel classes for every table or concept, the inducer checks if an equivalent concept already exists in a loaded ontology and reuses it.":
    "グラウンディングは、誘導したオントロジーを既存の広く知られたオントロジーに対応付けます。すべてのテーブルや概念に新しいクラスを作る代わりに、読み込み済みオントロジーに同等の概念があるか確認して再利用します。",
  "This improves interoperability — your ontology shares vocabulary with industry standards (Schema.org, FIBO, Dublin Core, etc.) making it easier to integrate with other systems.":
    "業界標準（Schema.org、FIBO、Dublin Core など）と語彙を共有できるため相互運用性が向上し、ほかのシステムと統合しやすくなります。",
  "This run grounds against EXACTLY the ontologies selected here. Your namespace's accepted induced ontologies are pre-selected by default (so new runs converge with prior ones), but you can deselect them. With nothing selected, every table/concept is treated as novel.":
    "この実行では、ここで選択したオントロジーだけをグラウンディング先にします。名前空間で承認済みの誘導オントロジーは既定で選択されますが、解除できます。何も選択しない場合、すべてのテーブルと概念を新規として扱います。",
  "Pick the ontologies to ground against for this run. Accepted induced ontologies are pre-selected (deselect to skip). Load foundational/uploaded ontologies from the Reference ontologies tab first.":
    "この実行のグラウンディング先を選択します。承認済みの誘導オントロジーは事前に選択されています。基盤またはアップロード済みオントロジーは、先に「参照オントロジー」タブから読み込んでください。",
  "Ontologies still embedding or failed to ingest are shown but not selectable.":
    "埋め込み処理中または取り込みに失敗したオントロジーは表示されますが、選択できません。",
  "Could not load ontologies: {error}":
    "オントロジーを読み込めませんでした: {error}",
  "Pick loaded ontologies to ground against":
    "グラウンディング先の読み込み済みオントロジーを選択",
  "⚠️ Ingest failed": "⚠️ 取り込み失敗",
  "⏳ Embedding…": "⏳ 埋め込み処理中…",
  Induced: "誘導",
  Foundational: "基盤",
  Uploaded: "アップロード済み",
  Unknown: "不明",
  "Grounding mode": "グラウンディングモード",
  "Grounding modes": "グラウンディングモード",
  "Enhanced — Three-stage matching: exact name match → embedding similarity recall → LLM disambiguation for ambiguous candidates. Most accurate but incurs ~1 LLM call per table. Use when precision matters and cost is acceptable.":
    "拡張 — 完全な名前一致、埋め込み類似度による候補抽出、LLM による曖昧な候補の判別という 3 段階で照合します。最も高精度ですが、テーブルごとに約 1 回の LLM 呼び出しが発生します。",
  "Standard — Two-stage matching: exact name match → embedding similarity with a confidence threshold. Fully deterministic, no LLM cost. Use for large schemas where speed and cost are priorities.":
    "標準 — 完全な名前一致と、信頼度しきい値を使った埋め込み類似度の 2 段階で照合します。完全に決定的で LLM コストは発生しません。",
  "How to match source concepts against the selected ontologies.":
    "データソースの概念を選択したオントロジーに照合する方法です。",
  "Enhanced (recommended)": "拡張（推奨）",
  "Exact-name match + embedding recall + LLM disambiguation. Best accuracy, ~1 LLM call per table.":
    "完全な名前一致、埋め込み候補抽出、LLM による判別を行います。最も高精度で、テーブルごとに約 1 回の LLM 呼び出しが発生します。",
  "Exact-name match + embedding recall only. Deterministic, faster, no LLM cost.":
    "完全な名前一致と埋め込み候補抽出だけを行います。決定的で高速、LLM コストは発生しません。",
  "Confidence threshold: {percent}%": "信頼度しきい値: {percent}%",
  "Only concepts above this threshold are auto-matched. Lower = more matches but more false positives.":
    "このしきい値を超える概念だけを自動照合します。下げると照合数は増えますが、誤検出も増えます。",
  Proposals: "提案",
  "Reference ontologies": "参照オントロジー",
  Ready: "準備完了",
  "Parse failed": "解析失敗",
  Ingesting: "取り込み中",
  accepted: "承認済み",
  "accept failed": "承認失敗",
  rejected: "却下済み",
  failed: "失敗",
  "Inducing…": "誘導中…",
  "Syncing embeddings…": "埋め込みを同期中…",
  accepting: "承認中",
  pending: "待機中",
  updated: "更新済み",
  cancelled: "キャンセル済み",
  "Failed to delete ontology: {error}":
    "オントロジーを削除できませんでした: {error}",
  "Failed to delete ontology": "オントロジーを削除できませんでした",
  '"{name}" uploaded. Parsing and embedding run in the background — class and embedding counts will appear here once ingestion completes. Refresh in a moment to check progress.':
    "「{name}」をアップロードしました。解析と埋め込みはバックグラウンドで実行され、取り込みが完了するとクラス数と埋め込み数が表示されます。しばらくしてから更新してください。",
  "{count} induced ontology in this namespace.":
    "この名前空間には誘導オントロジーが {count} 件あります。",
  "{count} induced ontologies in this namespace.":
    "この名前空間には誘導オントロジーが {count} 件あります。",
  "View in Explorer": "エクスプローラーで表示",
  "Ontology uploaded — ingestion in progress":
    "オントロジーをアップロードしました — 取り込み処理中",
  "Could not load ontologies": "オントロジーを読み込めませんでした",
  'Delete ontology "{name}"?': "オントロジー「{name}」を削除しますか？",
  'Type "delete" to confirm': "確認のため「delete」と入力してください",
  Title: "タイトル",
  Actions: "アクション",
  "Failed to load {name}: {error}": "{name} を読み込めませんでした: {error}",
  "unknown error": "不明なエラー",
  Load: "読み込む",
  "Delete in progress": "削除処理中",
  "Delete the induced ontology first — it's grounded against this reference, so this can't be removed while it exists. Open it from Explorer → Ontologies and use Delete ontology there.":
    "先に誘導オントロジーを削除してください。この参照オントロジーをグラウンディング先としているため、誘導オントロジーが存在する間は削除できません。エクスプローラーの「オントロジー」から開き、「オントロジーを削除」を使用してください。",
  "No induced ontologies yet. Run an induction and accept its proposal to see one here.":
    "誘導オントロジーはまだありません。誘導を実行して提案を承認すると、ここに表示されます。",
  "No foundational ontologies loaded yet. Load one from the catalog below.":
    "読み込み済みの基盤オントロジーはありません。以下のカタログから読み込んでください。",
  "No uploaded ontologies yet. Use Upload your own ontology above.":
    "アップロード済みのオントロジーはありません。上の「独自オントロジーをアップロード」を使用してください。",
  "No reference ontologies yet. Load one from the catalog, or upload your own.":
    "参照オントロジーはまだありません。カタログから読み込むか、独自のものをアップロードしてください。",
  "Ontologies available for grounding. Load one from the catalog, or upload your own.":
    "グラウンディングに利用できるオントロジーです。カタログから読み込むか、独自のものをアップロードしてください。",
  "Filter by ontology type": "オントロジー種別でフィルター",
  "All ({count})": "すべて（{count}）",
  "Uploaded ({count})": "アップロード済み（{count}）",
  "Foundational ({count})": "基盤（{count}）",
  "Upload your own ontology": "独自オントロジーをアップロード",
  "Reference Ontologies": "参照オントロジー",
  "Upload your own ontology file (Turtle, RDF/XML, or JSON-LD). For a curated public ontology (e.g. FIBO, Schema.org), use the Load action on its catalog row instead.":
    "独自のオントロジーファイル（Turtle、RDF/XML、JSON-LD）をアップロードします。FIBO や Schema.org などの公開オントロジーは、カタログ行の「読み込む」を使用してください。",
  "Ontology IRI": "オントロジー IRI",
  "Canonical IRI (e.g. http://example.org/myonto/). Used as the ontology_id.":
    "正規 IRI（例: http://example.org/myonto/）。ontology_id として使用されます。",
  "Display title": "表示タイトル",
  "My internal ontology": "社内オントロジー",
  File: "ファイル",
  "Turtle (.ttl), RDF/XML (.rdf), or JSON-LD (.jsonld).":
    "Turtle（.ttl）、RDF/XML（.rdf）、JSON-LD（.jsonld）。",
  "Drop ontology file here": "オントロジーファイルをここにドロップ",
  "Proposal ID": "提案 ID",
  Unstructured: "非構造化",
  Structured: "構造化",
  "{count} class": "{count} クラス",
  "{count} classes": "{count} クラス",
  "{count} table": "{count} テーブル",
  "No proposals yet.": "提案はまだありません。",
  "Failed to load graph": "グラフを読み込めませんでした",
  "Search failed": "検索に失敗しました",
  "Failed to load {name}": "{name} を読み込めませんでした",
  "Failed to open graph view": "グラフ表示を開けませんでした",
  Graph: "グラフ",
  "All ontologies": "すべてのオントロジー",
  "Failed to load ontology classes": "オントロジークラスを読み込めませんでした",
  "Failed to expand {name}": "{name} を展開できませんでした",
  View: "表示",
  List: "一覧",
  "Filter classes...": "クラスをフィルター...",
  "Search classes, properties...": "クラス、プロパティを検索...",
  "Restrict classes by ontology": "オントロジーでクラスを絞り込む",
  Search: "検索",
  "No results found. Try a different search term.":
    "結果が見つかりません。別の検索語を試してください。",
  "No classes found in this namespace yet.":
    "この名前空間にはクラスがまだありません。",
  "Showing {shown} of {total} root classes · double-click a class to expand its sub-classes":
    "{total} 件中 {shown} 件のルートクラスを表示 · クラスをダブルクリックするとサブクラスを展開します",
  "{nodes} nodes · {edges} edges · double-click a class to expand its sub-classes":
    "{nodes} ノード · {edges} エッジ · クラスをダブルクリックするとサブクラスを展開します",
  "{count} sub-class couldn't be loaded.":
    "{count} 件のサブクラスを読み込めませんでした。",
  "{count} sub-classes couldn't be loaded.":
    "{count} 件のサブクラスを読み込めませんでした。",
  Dismiss: "閉じる",
  "Loading classes…": "クラスを読み込み中…",
  Class: "クラス",
  "Couldn't load classes. See the error above and retry.":
    "クラスを読み込めませんでした。上のエラーを確認して再試行してください。",
  "No classes match your search.": "検索に一致するクラスがありません。",
  "Close detail panel": "詳細パネルを閉じる",
  Expand: "展開",
  "Graph view": "グラフ表示",
  "Some details couldn't be loaded.": "一部の詳細を読み込めませんでした。",
  Retry: "再試行",
  "Access denied": "アクセスが拒否されました",
  "Query resolution timed out": "質問の処理がタイムアウトしました",
  "Query resolution failed": "質問を処理できませんでした",
  "No result for this question": "この質問に対する結果はありませんでした",
  "The question could not be turned into a query":
    "質問をクエリに変換できませんでした",
  "A table in the question matches more than one source":
    "質問内のテーブルが複数のデータソースに一致します",
  "A data source is unavailable": "データソースを利用できません",
  "Received malformed response from server":
    "サーバーの応答の形式が正しくありません",
  "Your session has expired. Sign in again.":
    "セッションの有効期限が切れました。もう一度サインインしてください。",
  "The request failed": "リクエストに失敗しました",
  "The Playground's query service is not available in this environment yet, so questions cannot be sent.":
    "この環境ではプレイグラウンドのクエリサービスをまだ利用できないため、質問を送信できません。",
  "Kind:": "種別:",
  "Description:": "説明:",
  "Synonyms:": "同義語:",
  "Defined in ontology:": "定義元オントロジー:",
  "Defined in ontologies:": "定義元オントロジー:",
  "Relationships ({count})": "リレーションシップ（{count}）",
  Predicate: "述語",
  Neighbor: "隣接要素",
  "Attributes ({count})": "属性（{count}）",
  Attribute: "属性",
  "Type / target": "型 / 参照先",
  "Matches ({count})": "一致（{count}）",
  "Near-duplicate / grounding links (skos:closeMatch / exactMatch) — drawn as edges in the graph; not counted as relationships.":
    "近似重複またはグラウンディングのリンク（skos:closeMatch / exactMatch）です。グラフではエッジとして描画され、リレーションシップ数には含まれません。",
  "Match type": "一致種別",
  "Browse the ontologies in this namespace, the classes inside them, and the sources they were induced from.":
    "この名前空間のオントロジー、そのクラス、誘導元データソースを参照します。",
  "Inducted sources": "誘導済みデータソース",
  "Could not load inducted sources":
    "誘導済みデータソースを読み込めませんでした",
  Datasource: "データソース",
  Label: "ラベル",
  "N/A": "該当なし",
  "{count} (novel)": "{count}（新規）",
  "No inducted sources yet. Run an induction to see the sources it used.":
    "誘導済みデータソースはまだありません。誘導を実行すると使用したデータソースが表示されます。",
  "Data sources that have fed an induction in this namespace.":
    "この名前空間の誘導に使用されたデータソースです。",
  Axioms: "公理",
  "No ontologies yet. Run an induction, or load a reference ontology from the Induction page.":
    "オントロジーはまだありません。誘導を実行するか、誘導ページから参照オントロジーを読み込んでください。",
  "No ontologies of this type.": "この種別のオントロジーはありません。",
  "Every ontology registered in this namespace. Open an induced ontology to browse its classes and relationships.":
    "この名前空間に登録されたすべてのオントロジーです。誘導オントロジーを開くと、クラスとリレーションシップを参照できます。",
  "Induced ({count})": "誘導（{count}）",
  "Failed to delete": "削除できませんでした",
  "Failed to load ontology source":
    "オントロジーのソースを読み込めませんでした",
  "Missing ontology": "オントロジーが指定されていません",
  "No ontology was specified.": "オントロジーが指定されていません。",
  "A delete is already in progress for this ontology.":
    "このオントロジーの削除処理はすでに進行中です。",
  "Download .ttl": ".ttl をダウンロード",
  "Delete ontology": "オントロジーを削除",
  "Induced Ontology": "誘導オントロジー",
  "Could not load graph contents": "グラフ内容を読み込めませんでした",
  "Showing a partial view": "一部のみ表示しています",
  "This ontology is larger than the page the tables load, so they show the first {classesShown} of {classesTotal} classes, {relationshipsShown} of {relationshipsTotal} relationships, and {attributesShown} of {attributesTotal} attributes. Download the .ttl for the complete ontology.":
    "このオントロジーは表で読み込めるページより大きいため、クラスは {classesTotal} 件中先頭 {classesShown} 件、リレーションシップは {relationshipsTotal} 件中 {relationshipsShown} 件、属性は {attributesTotal} 件中 {attributesShown} 件を表示しています。完全なオントロジーは .ttl をダウンロードしてください。",
  "Delete failed — retry to try again":
    "削除に失敗しました — 再試行してください",
  Relationships: "リレーションシップ",
  Attributes: "属性",
  "Grounded against": "グラウンディング先",
  "None (all classes novel)": "なし（すべて新規クラス）",
  "{grounded} of {total} classes grounded":
    "{total} クラス中 {grounded} クラスをグラウンディング",
  "Induced ontology graph contents": "誘導オントロジーのグラフ内容",
  "Classes ({count})": "クラス（{count}）",
  Origin: "由来",
  Grounded: "グラウンディング済み",
  Novel: "新規",
  "Grounded to": "グラウンディング先",
  "No classes persisted in the graph yet. If you just accepted a proposal, the graph may still be materializing — refresh in a moment.":
    "グラフに保存されたクラスはまだありません。提案を承認した直後はグラフを構築中の可能性があるため、しばらくしてから更新してください。",
  Relationship: "リレーションシップ",
  "Subject class": "主語クラス",
  "Object class": "目的語クラス",
  "No object-property relationships persisted in the graph.":
    "グラフに保存されたオブジェクトプロパティのリレーションシップはありません。",
  Datatype: "データ型",
  "No datatype-property attributes persisted in the graph.":
    "グラフに保存されたデータタイププロパティの属性はありません。",
  "Could not load source": "ソースを読み込めませんでした",
  "Loading source…": "ソースを読み込み中…",
  "No source available for this ontology.":
    "このオントロジーのソースはありません。",
  "Missing class": "クラスが指定されていません",
  "No class was specified.": "クラスが指定されていません。",
  "Could not load class": "クラスを読み込めませんでした",
  "Class relationships and attributes": "クラスのリレーションシップと属性",
  "This class has no object-property relationships.":
    "このクラスにはオブジェクトプロパティのリレーションシップがありません。",
  "This class has no datatype-property attributes.":
    "このクラスにはデータタイププロパティの属性がありません。",
  "Cedar authorizes each request on principal, action, and resource before any tier runs.":
    "Cedar は各層の実行前に、principal、action、resource に基づいてリクエストを認可します。",
  "The SQL Firewall checks compiled SQL against each role's table allowlist and column denylist.":
    "SQL Firewall は、コンパイル済み SQL をロールごとのテーブル許可リストと列拒否リストに照らして検査します。",
  "Bedrock Guardrails filter prompts and outputs.":
    "Bedrock Guardrails はプロンプトと出力をフィルターします。",
  "Demo 1. Ask “total claims by region” for deterministic Tier 1, then “claims count” to reach the same metric through a synonym.":
    "デモ 1。「total claims by region」で決定的な Tier 1 を確認し、続けて「claims count」で同義語から同じメトリクスに到達します。",
  "Demo 2. Ask “show me all claims with amount greater than 10000” to see Tier 2 with compiled SPARQL and SQL.":
    "デモ 2。「show me all claims with amount greater than 10000」で、コンパイルされた SPARQL と SQL を使う Tier 2 を確認します。",
  "Demo 2 fallback. Ask “list all customers in northeast region”; when the Athena table is absent, the system falls through to Tier 3 without hiding the failure.":
    "デモ 2 のフォールバック。「list all customers in northeast region」を実行し、Athena テーブルが無い場合に失敗を隠さず Tier 3 へ移ることを確認します。",
  "Demo 3. Ask “what is the claims filing process” for a cited Tier 3 answer, then “explain underwriting guidelines” to see an honest low-confidence refusal.":
    "デモ 3。「what is the claims filing process」で引用付きの Tier 3 回答を確認し、続けて「explain underwriting guidelines」で低信頼度時の明示的な回答拒否を確認します。",
  "Demo 4. Choose Re-run as Tier 3 on a Tier 1 answer and compare the structurally different result.":
    "デモ 4。Tier 1 の回答で「Tier 3 として再実行」を選び、構造の異なる結果を比較します。",
  "Demo 5. Submit an empty query or a namespace with special characters to see fail-fast validation in under 100 ms.":
    "デモ 5。空のクエリまたは特殊文字を含む名前空間を送信し、100 ミリ秒未満の早期検証エラーを確認します。",
  "Demo 6. Copy the request-ID chip on any answer to follow it through the rationale drawer and CloudWatch.":
    "デモ 6。任意の回答にある request-ID チップをコピーし、根拠ドロワーと CloudWatch で追跡します。",
  "Back to class": "クラスに戻る",
  "Edit raw": "Raw データを編集",
  Apply: "適用",
  "Domain (class)": "ドメイン（クラス）",
  Range: "範囲",
  "Edit raw Turtle": "Turtle を直接編集",
  " ({type} match) ": "（{type} 一致）",
  "Exact vs close match": "完全一致と近似一致",
  "About exact vs close match": "完全一致と近似一致について",
  "Exact: the same concept as the foundational class (skos:exactMatch).":
    "完全一致: 基盤クラスと同一の概念です（skos:exactMatch）。",
  "Close: closely related but not identical (skos:closeMatch).":
    "近似一致: 密接に関連していますが同一ではありません（skos:closeMatch）。",
  "Ambiguous match to {name}": "{name} への曖昧な一致",
  " (low confidence, review Grounding tab)":
    "（信頼度が低いため、グラウンディングタブでレビューしてください）",
  "Primary key (owl:hasKey)": "主キー（owl:hasKey）",
  Inheritance: "継承",
  "PK-sharing": "主キー共有",
  " subclass detected from shared primary key":
    "（共有主キーからサブクラスを検出）",
  "Suggested parent": "提案された親クラス",
  "Suggested subclass": "提案されたサブクラス",
  " unconfirmed — review before accepting":
    "（未確認 — 承認前にレビューしてください）",
  Property: "プロパティ",
  "Target class": "対象クラス",
  "No relationships.": "リレーションシップはありません。",
  "No attributes.": "属性はありません。",
  "Grounding ({count})": "グラウンディング（{count}）",
  "No foundational grounding evaluated for this class.":
    "このクラスでは基盤オントロジーとのグラウンディングが評価されていません。",
  Match: "一致",
  "No sibling matches to other proposal classes.":
    "提案内の他のクラスとの一致はありません。",
  "Mapping: {table}": "マッピング: {table}",
  "Source column": "ソース列",
  "FK → {target}": "外部キー → {target}",
  "No column mappings parsed.": "解析できる列マッピングがありません。",
  "View raw R2RML": "Raw R2RML を表示",
  "Source (Turtle)": "ソース（Turtle）",
  " (unsaved — click Save changes to apply)":
    "（未保存 — 適用するには「変更を保存」をクリック）",
  " from {ontology}": "（{ontology} 由来）",
  " — exact name identity": " — 名前が完全に一致",
  " — low confidence, review before accepting":
    " — 信頼度が低いため、承認前にレビューしてください",
  "Kept novel (unsaved — click Save changes to apply)":
    "新規概念のまま保持（未保存 — 適用するには「変更を保存」をクリック）",
  "No confident match — {count} suggestion below":
    "確信度の高い一致はありません — 以下に {count} 件の候補があります",
  "No confident match — {count} suggestions below":
    "確信度の高い一致はありません — 以下に {count} 件の候補があります",
  "Novel concept — no foundational match":
    "新規概念 — 基盤オントロジーとの一致なし",
  "Reasoning: {reason}": "根拠: {reason}",
  "Scores below are embedding similarity (semantic closeness of the table description to each class definition). The match above was decided by name identity, not embedding score.":
    "以下のスコアは埋め込み類似度（テーブル説明と各クラス定義の意味的な近さ）です。上の一致は埋め込みスコアではなく、名前の同一性によって決定されました。",
  "Grounding candidate": "グラウンディング候補",
  "Ground to {name}": "{name} にグラウンディング",
  "Grounded to {name}": "{name} にグラウンディング済み",
  "Candidate class": "候補クラス",
  Score: "スコア",
  "Match confidence": "一致の信頼度",
  "About the match confidence score": "一致信頼度スコアについて",
  "How closely the table matches each candidate class, from 0 to 1 (higher is stronger).":
    "テーブルと各候補クラスの一致度を 0 から 1 で表します（高いほど強い一致です）。",
  "Enhanced mode blends embedding similarity with LLM confidence; Standard mode uses similarity alone.":
    "拡張モードは埋め込み類似度と LLM の信頼度を組み合わせ、標準モードは類似度のみを使用します。",
  "No foundational grounding candidates.":
    "基盤オントロジーのグラウンディング候補はありません。",
  "Clears grounding so this class becomes a new concept with no foundational link. Use when no candidate is a real match. Staged until you Save changes.":
    "グラウンディングを解除し、このクラスを基盤リンクのない新規概念にします。実際に一致する候補がない場合に使用します。「変更を保存」するまで仮保存されます。",
  "Mark novel (no grounding)": "新規概念にする（グラウンディングなし）",
  custom: "カスタム",
  required: "必須",
  unique: "一意",
  positive: "正数",
  reference: "参照",
  datatype: "データ型",
  "SHACL Constraints": "SHACL 制約",
  Beta: "ベータ",
  "SHACL constraints": "SHACL 制約",
  "About SHACL constraints": "SHACL 制約について",
  "Context Ontology Accelerator pre-fills them from your database schema, and Infer adds domain rules using an AI model.":
    "Context Ontology Accelerator がデータベーススキーマから事前設定し、「制約を推論」で AI モデルを使ったドメインルールを追加します。",
  "Validate compiles the enabled rules and checks the proposal against them; violations are reported before you accept.":
    "「検証」は有効なルールをコンパイルして提案を確認し、承認前に違反を報告します。",
  "({count} active)": "（{count} 件有効）",
  "Uses an AI model to suggest domain rules the schema can't capture (value ranges, date ordering, allowed status values). Suggestions are tagged LLM to keep or remove.":
    "AI モデルを使い、スキーマだけでは表現できないドメインルール（値の範囲、日付の順序、許可されるステータス値）を提案します。提案には LLM タグが付き、保持または削除できます。",
  "Infer constraints": "制約を推論",
  "Compiles the enabled constraints into SHACL shapes and checks the proposal against them, reporting violations below. Also unlocks Export SHACL.":
    "有効な制約を SHACL シェイプへコンパイルし、提案を検証して違反を下に表示します。「SHACL をエクスポート」も有効になります。",
  Validate: "検証",
  "Downloads the compiled constraints as a standard SHACL Turtle file you can version, share, or run in any SHACL validator. Enabled after you run Validate.":
    "コンパイル済み制約を標準 SHACL Turtle ファイルとしてダウンロードします。バージョン管理、共有、任意の SHACL バリデーターでの実行が可能です。「検証」の実行後に有効になります。",
  "Export SHACL": "SHACL をエクスポート",
  "Inferring domain constraints from ontology...":
    "オントロジーからドメイン制約を推論しています...",
  "SHACL validation passed": "SHACL 検証に合格しました",
  "SHACL validation failed": "SHACL 検証に失敗しました",
  "No constraint config available. Run a new induction to auto-generate constraints from database schema.":
    "制約設定がありません。新しい誘導を実行すると、データベーススキーマから制約が自動生成されます。",
  "Per class: enable the rules to enforce.":
    "クラスごとに適用するルールを有効にします。",
  "Badges legend": "バッジの凡例",
  "About constraint sources and types": "制約のソースと種類について",
  "DB: from your database schema (NOT NULL, UNIQUE, keys, column types).":
    "DB: データベーススキーマ由来です（NOT NULL、UNIQUE、キー、列型）。",
  "LLM: a domain rule suggested by Infer. Review before trusting.":
    "LLM: 推論によって提案されたドメインルールです。使用前にレビューしてください。",
  "Custom: a rule you added (natural language or pasted SHACL).":
    "カスタム: 自然言語または貼り付けた SHACL として追加したルールです。",
  Types: "種類",
  "required: field must have a value. unique: at most one value per record. reference: must point to a related record. datatype: pins the value's type. positive: value above a minimum.":
    "必須: 項目には値が必要です。一意: レコードごとに値は最大 1 件です。参照: 関連レコードを指す必要があります。データ型: 値の型を固定します。正数: 最小値を超える必要があります。",
  "Enable constraint {name}": "制約 {name} を有効化",
  "Add custom rule": "カスタムルールを追加",
  'Natural-language rules are recorded for reviewer context but are not automatically compiled into SHACL. To enforce a rule, express it as a structured constraint above or paste SHACL in "Custom SHACL (advanced)".':
    "自然言語ルールはレビュー用の情報として記録されますが、SHACL には自動コンパイルされません。ルールを適用するには、上の構造化制約として表現するか、「カスタム SHACL（詳細）」に SHACL を貼り付けてください。",
  "Natural-language constraint rule": "自然言語の制約ルール",
  "e.g., Every policy must have a premium amount greater than zero":
    "例: すべての保険契約には 0 より大きい保険料が必要",
  "Custom SHACL (advanced)": "カスタム SHACL（詳細）",
  "Paste additional SHACL shapes in Turtle format. These are appended verbatim to the compiled constraints.":
    "追加の SHACL シェイプを Turtle 形式で貼り付けます。コンパイル済み制約へそのまま追加されます。",
  "Custom SHACL shapes (Turtle)": "カスタム SHACL シェイプ（Turtle）",
  "Proposed classes": "提案されたクラス",
  "({count} classes)": "（{count} クラス）",
  "Select a class to view its relationships, attributes, and mappings.":
    "クラスを選択すると、リレーションシップ、属性、マッピングを確認できます。",
  "Edit selected": "選択項目を編集",
  "About class origin": "クラスの生成元について",
  "Grounded: matched to a foundational ontology, reusing standard vocabulary.":
    "グラウンディング済み: 基盤オントロジーと一致し、標準語彙を再利用しています。",
  "Ambiguous: low-confidence match, review before accepting.":
    "曖昧: 信頼度の低い一致です。承認前にレビューしてください。",
  "Novel: created fresh, no confident match.":
    "新規: 確信度の高い一致がなく、新しく作成されました。",
  "Open a class and see its Grounding tab to change the match.":
    "クラスを開き、グラウンディングタブで一致先を変更できます。",
  Ambiguous: "曖昧",
  Matches: "一致",
  "No classes in this proposal.": "この提案にはクラスがありません。",
  "Prefixes (shared)": "プレフィックス（共有）",
  "Ungrouped properties": "未分類のプロパティ",
  "Properties whose domain class is not in this proposal.":
    "ドメインクラスがこの提案に含まれないプロパティです。",
  Domain: "ドメイン",
  Pending: "レビュー待ち",
  "Accepting…": "承認中…",
  Accepted: "承認済み",
  "Accept failed": "承認に失敗",
  Cancelled: "キャンセル済み",
  "Proposal updated": "更新済み",
  "Repair {issues} datatype issue across {names} datatype name":
    "{names} 件のデータ型名にある {issues} 件の問題を修復",
  "Repair {issues} datatype issue across {names} datatype names":
    "{names} 件のデータ型名にある {issues} 件の問題を修復",
  "Repair {issues} datatype issues across {names} datatype name":
    "{names} 件のデータ型名にある {issues} 件の問題を修復",
  "Repair {issues} datatype issues across {names} datatype names":
    "{names} 件のデータ型名にある {issues} 件の問題を修復",
  "Apply repair": "修復を適用",
  "These datatype names use non-standard spelling. Applying the repair rewrites them to the correct XSD datatype in your saved proposal. Your queries already work (the served copy is auto-corrected) — repairing keeps the saved ontology consistent with what gets served.":
    "これらのデータ型名には標準外の表記が使われています。修復を適用すると、保存済み提案内の正しい XSD データ型へ書き換えられます。クエリはすでに動作します（提供時のコピーでは自動修正されます）が、修復すると保存済みオントロジーと提供内容が一致します。",
  Change: "変更",
  Affected: "影響範囲",
  "non-standard capitalization": "標準外の大文字・小文字",
  "not a valid XSD datatype name": "有効な XSD データ型名ではありません",
  "{count} reference": "{count} 件の参照",
  "{count} references": "{count} 件の参照",
  "Validation {status}…": "検証 {status}…",
  "Running HermiT reasoner + structural metrics + OoPS! (if enabled)":
    "HermiT 推論エンジン、構造メトリクス、OoPS!（有効な場合）を実行しています",
  "Validation failed": "検証に失敗しました",
  "Validation passed": "検証に合格しました",
  "Validation failed: {count} error": "検証に失敗: {count} 件のエラー",
  "Validation failed: {count} errors": "検証に失敗: {count} 件のエラー",
  "Validation not started": "検証を開始できませんでした",
  "The validation service is busy right now. Wait a moment and run Validate again.":
    "検証サービスが混み合っています。しばらく待ってから、もう一度「検証」を実行してください。",
  "{errors} error · {warnings} warning · {infos} info":
    "エラー {errors} 件 · 警告 {warnings} 件 · 情報 {infos} 件",
  "Object props": "オブジェクトプロパティ",
  "Datatype props": "データ型プロパティ",
  "Max depth": "最大深度",
  "Repair {count} datatype issue": "データ型の問題 {count} 件を修復",
  "Repair {count} datatype issues": "データ型の問題 {count} 件を修復",
  "Failed to parse ontology Turtle": "オントロジー Turtle の解析に失敗しました",
  "Could not apply this edit: the entry's original text was not found in the Turtle (it may have changed since you opened it). Close and re-open the entry, then try again.":
    "この編集を適用できませんでした。エントリの元のテキストが Turtle 内に見つかりません（開いた後に変更された可能性があります）。エントリを閉じて開き直し、再試行してください。",
  "Datatype repair failed: {error}": "データ型の修復に失敗しました: {error}",
  "Merged into ontology {id}": "オントロジー {id} にマージしました",
  "Accept failed. Re-accept to retry once the cause is resolved.":
    "承認に失敗しました。原因を解消してから再度承認してください。",
  "Accept is still in progress after 5 minutes. The ingest may complete in the background — refresh the page to recheck.":
    "5 分経過しても承認処理が進行中です。バックグラウンドで取り込みが完了する可能性があるため、ページを更新して再確認してください。",
  "Could not load proposal": "提案を読み込めませんでした",
  "About proposals": "提案について",
  "Saves your edits (Turtle, R2RML, grounding choices) to the proposal without accepting it.":
    "編集内容（Turtle、R2RML、グラウンディングの選択）を、承認せずに提案へ保存します。",
  "Read-only quality checks: reasoner consistency (HermiT), structural metrics, and design pitfalls (OoPS!, if enabled). Doesn't change the proposal.":
    "読み取り専用の品質チェックです。推論の整合性（HermiT）、構造メトリクス、設計上の問題（OoPS!、有効な場合）を確認します。提案は変更しません。",
  "Accept proposal": "提案を承認",
  // Proposal page: the Actions menu and the accept and cancel dialogs.
  "Cancel proposal": "提案をキャンセル",
  'Cancel proposal "{name}"?': "提案「{name}」をキャンセルしますか？",
  "Keep proposal": "提案を保持",
  "You can't edit or accept a cancelled proposal, here or in the Ontology designer.":
    "キャンセルした提案は、このページでもオントロジーデザイナーでも編集や承認ができません。",
  "Accepting publishes this proposal as the namespace's next ontology version.":
    "承認すると、この提案が名前空間の次のオントロジーバージョンとして公開されます。",
  "Deploys the new version as soon as it is published, so it becomes the served ontology. Clear this to deploy it later from {versions}.":
    "公開後すぐに新しいバージョンをデプロイし、提供中のオントロジーにします。オフにすると、後で{versions}からデプロイできます。",
  "Proposal {id}…": "提案 {id}…",
  "{label} · {id} · {date}": "{label}・{id}・{date}",
  "Unsaved edits. Click Save changes to upload.":
    "未保存の編集があります。「変更を保存」をクリックしてアップロードしてください。",
  "Choose which edits to save": "保存する編集を選択してください",
  "Discard grounding choices": "グラウンディングの選択を破棄",
  "Discard Turtle edits": "Turtle の編集を破棄",
  "Grounding choices rebuild the ontology, so grounding and Turtle edits must be saved separately.":
    "グラウンディングの選択によってオントロジーが作り直されるため、グラウンディングと Turtle の編集は別々に保存する必要があります。",
  "Grounding overrides and Turtle edits must be saved separately":
    "グラウンディングの変更と Turtle の編集は別々に保存してください",
  "Could not save changes": "変更を保存できませんでした",
  "{message} Nothing was saved, so you can retry this save as-is.":
    "{message} 何も保存されていないため、このまま保存をやり直せます。",
  "The server refused this save: {message} Retrying unchanged will fail the same way.":
    "サーバーがこの保存を拒否しました: {message} 変更せずにやり直しても同じように失敗します。",
  "This save was rejected as malformed: {message}":
    "形式が正しくないため、この保存は拒否されました: {message}",
  "Failed to save proposal changes": "提案の変更を保存できませんでした",
  Failed: "失敗",
  "Previous accept attempt failed": "前回の承認処理に失敗しました",
  "Accepting proposal…": "提案を承認中…",
  "Waiting for embeddings to become searchable in the vector index.":
    "埋め込みがベクトルインデックスで検索可能になるのを待っています。",
  "Publishing a new ontology version (merge, snapshot, VKG artifacts).":
    "新しいオントロジーバージョンを公開しています（マージ、スナップショット、VKG ファイル）。",
  "Save or discard your edits first": "先に編集を保存するか破棄してください",
  "Accept with unrepaired datatype issues?":
    "未修復のデータ型問題があるまま承認しますか？",
  "Accept anyway": "そのまま承認",
  "Repair & accept": "修復して承認",
  "This proposal has {count} datatype reference that uses non-standard spelling. If you accept without repairing, it is stored as-is in your ontology and any downloads (queries still work — the served copy is auto-corrected). Repairing first keeps your saved ontology consistent everywhere.":
    "この提案には標準外の表記を使うデータ型参照が {count} 件あります。修復せずに承認すると、オントロジーとダウンロード内容にはそのまま保存されます（クエリは動作し、提供時のコピーでは自動修正されます）。先に修復すると、保存済みオントロジーを一貫した状態に保てます。",
  "This proposal has {count} datatype references that use non-standard spelling. If you accept without repairing, they are stored as-is in your ontology and any downloads (queries still work — the served copy is auto-corrected). Repairing first keeps your saved ontology consistent everywhere.":
    "この提案には標準外の表記を使うデータ型参照が {count} 件あります。修復せずに承認すると、オントロジーとダウンロード内容にはそのまま保存されます（クエリは動作し、提供時のコピーでは自動修正されます）。先に修復すると、保存済みオントロジーを一貫した状態に保てます。",
  "Pending: ready to review and edit.":
    "レビュー待ち: レビューと編集ができます。",
  "Accepting: publishing the draft as the next ontology version.":
    "承認中: ドラフトを次のオントロジーバージョンとして公開しています。",
  "Updated: edits saved, not yet accepted.":
    "更新済み: 編集は保存済みですが、まだ承認されていません。",
  "Rejected / Cancelled: closed without publishing. A designer draft it had stays readable.":
    "却下済み / キャンセル済み: 公開されずに終了しました。デザイナーのドラフトがあった場合は、引き続き閲覧できます。",
  "Unstructured Induction": "非構造化データの誘導",
  "Structured Induction": "構造化データの誘導",
  "Lexical Graph": "語彙グラフ",
  "Tables / columns": "テーブル / 列",
  "Novel classes": "新規クラス",
  "New concepts created because they didn't match any grounding target.":
    "グラウンディング対象に一致しなかったため新しく作成された概念です。",
  "Classes that did match are reused (grounded) and not counted here. The graph colors them apart from the classes that are not grounded.":
    "一致したクラスは再利用（グラウンディング）され、ここには含まれません。グラフでは、それらをグラウンディングされていないクラスとは別の色で表示します。",
  "Loading ontology from storage…":
    "ストレージからオントロジーを読み込んでいます…",
  "Rendering ontology…": "オントロジーを描画しています…",
  "Ontology Turtle isn't valid": "オントロジー Turtle が無効です",
  "{error} The class list and graph won't update until the Turtle parses cleanly.":
    "{error} Turtle を正常に解析できるまで、クラス一覧とグラフは更新されません。",
  "Proposal graph": "提案グラフ",
  "Each cluster is a group of related classes; dashed purple arrows show subclass relationships. Click a class to inspect it, zoom in to read relationship names.":
    "クラスターは関連するクラスのまとまりで、紫色の破線矢印はサブクラス関係を表します。クラスをクリックすると詳細を確認でき、拡大するとリレーションシップ名が読めます。",
  "This proposal has {count} classes — too large to render as a graph (hidden above {maximum} for performance). Use the table and Turtle editor below to review and edit.":
    "この提案には {count} クラスあり、グラフとして描画するには大きすぎます（パフォーマンスのため {maximum} を超える場合は非表示）。下のテーブルと Turtle エディターでレビュー・編集してください。",
  "Rebuilding ontology with updated grounding...":
    "更新されたグラウンディングでオントロジーを再構築しています...",
  "R2RML Mapping": "R2RML マッピング",
  "R2RML mapping": "R2RML マッピング",
  "About R2RML mapping": "R2RML マッピングについて",
  "Maps each class and property back to its SQL table and columns, so questions about this ontology can be answered by querying the source database.":
    "各クラスとプロパティを元の SQL テーブルと列に対応付け、このオントロジーに関する質問をソースデータベースへのクエリで回答できるようにします。",
  "R2RML Turtle": "R2RML Turtle",
  "Ontology Source (Turtle)": "オントロジーソース（Turtle）",
  "Ontology Turtle": "オントロジー Turtle",
  "Constraint inference failed": "制約の推論に失敗しました",
  "Constraint inference timed out. Try again.":
    "制約の推論がタイムアウトしました。再試行してください。",
  "Edit: {name}": "編集: {name}",
  "Edit Turtle for {name}": "{name} の Turtle を編集",
  "Fetch metadata": "メタデータを取得",
  "Reads the source schema (tables, columns, types, keys). No row data.":
    "ソーススキーマ（テーブル、列、型、キー）を読み取ります。行データは読み取りません。",
  "Load grounding": "グラウンディングを読み込み",
  "Loads your chosen grounding ontologies for comparison. Skipped when no grounding is selected.":
    "選択したグラウンディング用オントロジーを比較のために読み込みます。選択がない場合はスキップされます。",
  Embeddings: "埋め込み",
  "Embeds each table and column to drive the similarity search in the next step.":
    "各テーブルと列を埋め込み、次のステップの類似検索に使用します。",
  "Match concepts": "概念を照合",
  "Matches concepts to the grounding ontologies (Enhanced mode uses an LLM; Standard uses similarity). Unmatched concepts become novel classes.":
    "概念をグラウンディング用オントロジーと照合します（拡張モードは LLM、標準モードは類似度を使用）。一致しない概念は新規クラスになります。",
  "Build OWL": "OWL を構築",
  "Builds the OWL ontology (a class per table, a property per column) plus R2RML mappings back to SQL.":
    "OWL オントロジー（テーブルごとにクラス、列ごとにプロパティ）と SQL へ戻る R2RML マッピングを構築します。",
  Persist: "保存",
  "Saves the ontology as a proposal. Nothing goes live until you accept it.":
    "オントロジーを提案として保存します。承認するまで公開されません。",
  Deterministic: "決定的",
  "AI-inferred": "AI 推論",
  "Auto-detected (PK-sharing)": "自動検出（主キー共有）",
  "Close class details": "クラス詳細を閉じる",
  "Subclass of": "次のサブクラス",
  Subclasses: "サブクラス",
  "Datatype properties": "データ型プロパティ",
  "Object properties": "オブジェクトプロパティ",
  "Inherited from {name}": "{name} から継承",
  "Remove this foundational ontology?": "この基盤オントロジーを削除しますか？",
  "Removing ": "",
  " deletes its graph triples and vector embeddings from this namespace, so it will no longer be available for grounding. It's a curated reference, so you can re-load it from the catalog afterward if needed.":
    " を削除すると、この名前空間からグラフトリプルとベクトル埋め込みが削除され、グラウンディングに使用できなくなります。これは管理された参照オントロジーのため、必要に応じて後からカタログから再読み込みできます。",
  "Deleting ": "",
  " permanently removes its classes, properties, graph triples, and vector embeddings from this namespace, so it can no longer ground future inductions and queries using its classes will stop returning results.":
    " を削除すると、そのクラス、プロパティ、グラフトリプル、ベクトル埋め込みがこの名前空間から完全に削除されます。今後の誘導でグラウンディングに使用できなくなり、そのクラスを使うクエリは結果を返さなくなります。",
  " permanently removes its graph triples, vector embeddings, and registry entry from this namespace. This is your own content and cannot be recovered.":
    " を削除すると、グラフトリプル、ベクトル埋め込み、レジストリエントリがこの名前空間から完全に削除されます。独自に追加した内容のため復元できません。",
  "{count} proposal awaiting review": "{count} 件の提案がレビュー待ちです",
  "{count} proposals awaiting review": "{count} 件の提案がレビュー待ちです",
  "Review proposal": "提案をレビュー",
  "New ontology changes have been proposed and are pending your review before they are added to the knowledge graph.":
    "オントロジーの変更が提案されています。ナレッジグラフへ追加する前にレビューしてください。",
  "Suggested inheritance": "提案された継承関係",
  "Looks like {child} could be a subclass of {parent}":
    "{child} は {parent} のサブクラスである可能性があります",
  "Auto-detected from PK-sharing — child and parent share the same primary-key column. Confirm to promote to rdfs:subClassOf, reject to leave the FK as a regular has-a relation.":
    "主キー共有から自動検出されました。子と親が同じ主キー列を共有しています。確定すると rdfs:subClassOf に昇格し、却下すると外部キーを通常の has-a 関係として残します。",
  Defer: "保留",
  "Found {count} similar pending suggestion on {parent}":
    "{parent} に対する類似の保留中提案が {count} 件見つかりました",
  "Found {count} similar pending suggestions on {parent}":
    "{parent} に対する類似の保留中提案が {count} 件見つかりました",
  "{children} share the same parent. Apply the same confirm to all?":
    "{children} は同じ親クラスを共有しています。すべて同様に確定しますか？",
  "Apply all {count}": "{count} 件すべてに適用",
  "Review individually": "個別にレビュー",
  "{instances} instances · {properties} properties":
    "インスタンス {instances} 件 · プロパティ {properties} 件",
  "Focus on this class": "このクラスにフォーカス",
  "Expand 1 hop": "1 ホップ展開",
  "Expand 2 hops": "2 ホップ展開",
  "Hide from graph": "グラフから非表示",
  "Edge labels": "エッジラベル",
  "Scroll to zoom · Drag to pan · Right-click for options":
    "スクロールでズーム · ドラッグで移動 · 右クリックでオプション",
  "{label} — double-click to expand sub-classes":
    "{label} — ダブルクリックでサブクラスを展開",
  "Not grounded": "未グラウンディング",
  "Grounded class": "グラウンディング済みクラス",
  "Full screen": "全画面表示",
  "Exit full screen": "全画面表示を終了",
  "Control Panel": "操作パネル",
  "Zoom In": "拡大",
  "Zoom Out": "縮小",
  "Fit View": "全体を表示",
  "Mini Map": "ミニマップ",
  "Show {count} standalone class": "孤立したクラス {count} 件を表示",
  "Show {count} standalone classes": "孤立したクラス {count} 件を表示",
  Reject: "却下",
  Members: "メンバー",
  Roles: "ロール",
  "Failed to load members: {error}":
    "メンバーの読み込みに失敗しました: {error}",
  "No platform-level grants yet.":
    "プラットフォームレベルの権限はまだありません。",
  "Platform members": "プラットフォームメンバー",
  "{count} match": "{count} 件一致",
  "Are you sure you want to revoke platform access for {count} principal?":
    "{count} 件のプリンシパルのプラットフォームアクセスを取り消しますか？",
  "Are you sure you want to revoke platform access for {count} principals?":
    "{count} 件のプリンシパルのプラットフォームアクセスを取り消しますか？",
  "Platform roles": "プラットフォームロール",
  "Filter roles": "ロールを絞り込み",
  "Find roles": "ロールを検索",
  "No platform roles defined.": "プラットフォームロールが定義されていません。",
  "Name may only contain letters, numbers, hyphens, underscores, and dots":
    "名前には英数字、ハイフン、アンダースコア、ドットのみ使用できます",
  "Grant platform access": "プラットフォームアクセスを付与",
  "Platform role": "プラットフォームロール",
  "Select a platform role": "プラットフォームロールを選択",
  "No platform roles available": "利用可能なプラットフォームロールがありません",
  "Failed to load role details.": "ロール詳細の読み込みに失敗しました。",
  "Principal type": "プリンシパル種別",
  "Group / Team": "グループ / チーム",
  "Failed to load your roles": "ロールの読み込みに失敗しました",
  "Loading roles...": "ロールを読み込んでいます...",
  "Your roles": "あなたのロール",
  "Roles could not be loaded.": "ロールを読み込めませんでした。",
  "No roles assigned.": "割り当てられたロールはありません。",
  "Namespaces ({count})": "名前空間（{count}）",
  "Namespace memberships": "所属する名前空間",
  "No namespace memberships.": "所属する名前空間はありません。",
  "Role details": "ロール詳細",
  "Cedar policy": "Cedar ポリシー",
  Healthy: "正常",
  "Checking...": "確認中...",
  Degraded: "機能低下",
  "Failed to fetch system health": "システム状態の取得に失敗しました",
  "Real-time health status of all backend storage and AI services":
    "バックエンドのストレージと AI サービスの稼働状態をリアルタイムで表示します",
  "Last checked: {time}": "最終確認: {time}",
  "Overall Status": "全体の状態",
  "All systems operational": "すべてのシステムが正常に稼働しています",
  "Checking backend health...": "バックエンドの状態を確認しています...",
  "Unreachable: {error}": "到達できません: {error}",
  "One or more systems degraded": "1 つ以上のシステムで機能が低下しています",
  "Storage Backends": "ストレージバックエンド",
  "Sources and metadata table": "データソースとメタデータのテーブル",
  "GraphRAG knowledge graph (Gremlin/openCypher)":
    "GraphRAG ナレッジグラフ（Gremlin/openCypher）",
  "Vector embeddings collection (AOSS)": "ベクトル埋め込みコレクション（AOSS）",
  "Ontology Induction": "オントロジー誘導",
  "Ontology Graph Store": "オントロジーグラフストア",
  "Neptune DB — RDF/OWL ontology triples":
    "Neptune DB — RDF/OWL オントロジートリプル",
  "Ontology Vector Store": "オントロジーベクトルストア",
  "OpenSearch — ontology embeddings and semantic search":
    "OpenSearch — オントロジー埋め込みとセマンティック検索",
  "Bedrock Embeddings": "Bedrock 埋め込み",
  "Amazon Bedrock — text embedding model for vector generation":
    "Amazon Bedrock — ベクトル生成用のテキスト埋め込みモデル",
  "Description LLM": "説明生成 LLM",
  "Amazon Bedrock Converse — LLM for entity descriptions and induction":
    "Amazon Bedrock Converse — エンティティ説明と誘導用の LLM",
  "Trace detail": "トレース詳細",
  "Trace {requestId}": "トレース {requestId}",
  "Loading trace for request {id}...":
    "リクエスト {id} のトレースを読み込んでいます...",
  unknown: "不明",
  "Back to Playground": "プレイグラウンドに戻る",
  "Loading trace...": "トレースを読み込んでいます...",
  "Resolution summary": "解決結果の概要",
  Answer: "回答",
  "Total latency": "合計レイテンシー",
  "Tier outcome": "Tier の結果",
  "Tier {tier} — {label}": "Tier {tier} — {label}",
  metric: "メトリクス",
  ontology: "オントロジー",
  knowledge: "ナレッジ",
  "Request ID": "リクエスト ID",
  human: "ユーザー",
  Model: "モデル",
  "Boundary controls": "境界制御",
  "Cedar: {status}": "Cedar: {status}",
  "SQL Firewall: {status}": "SQL ファイアウォール: {status}",
  "Guardrails: {status}": "ガードレール: {status}",
  allow: "許可",
  ok: "正常",
  passed: "通過",
  blocked: "ブロック",
  "n/a": "該当なし",
  "Compiled artifacts": "コンパイル済みアーティファクト",
  "SPARQL & SQL": "SPARQL と SQL",
  "No compiled artifacts for this request.":
    "このリクエストにはコンパイル済みアーティファクトがありません。",
  "Every tier the request passed through, with the MCP tool invoked and the per-step latency.":
    "リクエストが通過した各 Tier、呼び出された MCP ツール、ステップごとのレイテンシーを表示します。",
  "Tier trace": "Tier トレース",
  Step: "ステップ",
  Tier: "Tier",
  "Tier {tier}": "Tier {tier}",
  // Resolution labels for a tier-0 answer (did not resolve at a single tier).
  "Task plan": "タスクプラン",
  "Compound answer": "複合回答",
  "Follow-up question": "確認の質問",
  "Blocked by guardrail": "ガードレールによりブロック",
  "No matching source": "一致するソースがありません",
  "Multi-part answer": "複数パートの回答",
  Stage: "ステージ",
  Duration: "所要時間",
  Detail: "詳細",
  Resolved: "解決済み",
  Denied: "拒否",
  " (confidence {confidence})": "（信頼度 {confidence}）",
  " (truncated)": "（一部のみ表示）",
  " ({count} suppressed by SQL Firewall)":
    "（SQL ファイアウォールにより {count} 件抑制）",
  "Abandoned — {reason}.": "中止 — {reason}。",
  "Access authorized for {principal} (no row/column restrictions).":
    "{principal} のアクセスを認可しました（行・列の制限なし）。",
  "Access denied for principal {principal}.":
    "プリンシパル {principal} のアクセスを拒否しました。",
  "Ad Hoc Query": "アドホッククエリ",
  "Add table": "テーブルを追加",
  "Add value": "値を追加",
  "Add {label}": "{label}を追加",
  entries: "項目",
  classes: "クラス",
  topics: "トピック",
  tables: "テーブル",
  "Added {count} {items}.": "{items}を {count} 件追加しました。",
  "{count} skipped. {reasons}": "{count} 件をスキップしました。{reasons}",
  "{count} skipped. {reasons} And {remaining} other problem.":
    "{count} 件をスキップしました。{reasons} その他 {remaining} 件の問題があります。",
  "{count} skipped. {reasons} And {remaining} other problems.":
    "{count} 件をスキップしました。{reasons} その他 {remaining} 件の問題があります。",
  "Agentic Final Semantic Search": "エージェント最終セマンティック検索",
  "Agentic Retrieval Stop": "エージェント検索終了",
  "Agentic Session Start": "エージェントセッション開始",
  "Agentic Working Answer": "エージェント回答作成",
  "An unexpected error occurred while rendering this page.":
    "このページの表示中に予期しないエラーが発生しました。",
  "Answer Stability": "回答の安定性",
  "Applying guardrail": "ガードレールを適用中",
  "Ask a question against the governed surface...":
    "ガバナンスされた情報に質問してください...",
  "Assemble ontology context": "オントロジーコンテキストを構築",
  "Assemble response": "応答を構築",
  "Assembling response": "応答を構築中",
  "Authenticating with the configured Identity Provider...":
    "設定された ID プロバイダーで認証しています...",
  "Authentication failed. Redirecting...":
    "認証に失敗しました。リダイレクトしています...",
  "Authentication successful. Redirecting...":
    "認証に成功しました。リダイレクトしています...",
  Authorize: "認可",
  "Authorized.": "認可しました。",
  "Bedrock guardrail": "Bedrock ガードレール",
  "Breaking down the question": "質問を分解中",
  "Catalog Context": "カタログコンテキスト",
  "Catalog context": "カタログコンテキスト",
  "Catalog context loaded.": "カタログコンテキストを読み込みました。",
  "Cedar authorize": "Cedar 認可",
  "Checked metric catalog.": "メトリクスカタログを確認しました。",
  "Checking answer stability": "回答の安定性を確認中",
  "Checking stop signals": "停止シグナルを確認中",
  "Choosing the next tool": "次のツールを選択中",
  "Confidence too low, continuing": "信頼度が低いため検索を継続中",
  "Chose {strategy}.": "{strategy} を選択しました。",
  "Context Ontology Accelerator": "Context Ontology Accelerator",
  "Copy answer": "回答をコピー",
  Decompose: "分解",
  "Denied columns for row {row}": "{row} 行目の拒否対象列",
  "Dialect={dialect}": "方言={dialect}",
  "Discovering relationships": "関係を探索中",
  "Document chunks retrieved.": "文書チャンクを取得しました。",
  "Drafting an answer": "回答を作成中",
  Embed: "埋め込み",
  "Embed query": "クエリを埋め込み",
  "Embedded query ({count} dimensions).":
    "クエリを埋め込みました（{count} 次元）。",
  "Embedding failed: {error}": "埋め込みに失敗しました: {error}",
  "Embedding query": "クエリを埋め込み中",
  Empty: "空",
  Execute: "実行",
  "Execute SQL": "SQL を実行",
  "Execute SQL via VKG": "VKG 経由で SQL を実行",
  "Execute metric query": "メトリクスクエリを実行",
  "Execution plan": "実行計画",
  "Exploration Branch": "探索分岐",
  "Failed to render response": "応答を表示できませんでした",
  Field: "フィールド",
  "Final knowledge-base sweep": "ナレッジベースを最終検索中",
  "Finishing a sub-question": "サブクエスチョンを終了中",
  "Finishing retrieval": "検索を終了中",
  Firewall: "ファイアウォール",
  "Focusing the graph traversal": "グラフ探索範囲を絞り込み中",
  "Following up a lead": "手掛かりを追跡中",
  "Generate SPARQL": "SPARQL を生成",
  "Generate SQL": "SQL を生成",
  "Generated {count} tokens.": "{count} トークンを生成しました。",
  "Generating SQL": "SQL を生成中",
  "Graph Traverse": "グラフ探索",
  "Graph context": "グラフコンテキスト",
  "Graph traversal": "グラフ探索",
  "Graph traversed.": "グラフを探索しました。",
  Guardrail: "ガードレール",
  "Intent routed.": "意図をルーティングしました。",
  "Knowledge base searched.": "ナレッジベースを検索しました。",
  "Non-conforming rows withheld from the answer (strict mode).":
    "非準拠の行は回答から除外されました（厳格モード）。",
  Latency: "レイテンシー",
  "Lexical Baseline Retrieve": "字句ベースライン検索",
  "Lexical retrieval": "字句検索",
  "Lexical retrieval failed: {reason}.": "字句検索に失敗しました: {reason}。",
  "Llm Synthesize": "LLM 合成",
  "Loading ontology": "オントロジーを読み込み中",
  "Loading ontology context": "オントロジーコンテキストを読み込み中",
  "Match metric": "メトリクスを照合",
  'Matched {metric} but "{qualifier}" can\'t be applied to it; routing to structured query.':
    '{metric} に一致しましたが、"{qualifier}" を適用できないため構造化クエリへルーティングします。',
  "Metric Match": "メトリクス照合",
  "NL → SPARQL with confidence {confidence}.":
    "NL → SPARQL を信頼度 {confidence} で生成しました。",
  "NL→SQL skipped ({reason}); falling back to VKG.":
    "NL→SQL をスキップしました（{reason}）。VKG にフォールバックします。",
  "NL→SQL strategy abandoned.": "NL→SQL 戦略を中止しました。",
  "NL→SQL strategy failed": "NL→SQL 戦略に失敗",
  "Next Step Select": "次のステップを選択",
  "No Progress Step": "進展なしステップ",
  "No column restrictions. Add a table to deny specific columns.":
    "列の制限はありません。特定の列を拒否するテーブルを追加してください。",
  "No documents retrieved — the graph store timed out.":
    "文書を取得できませんでした — グラフストアがタイムアウトしました。",
  "No documents retrieved — {reason}.":
    "文書を取得できませんでした — {reason}。",
  "No matching metric; routing to structured query.":
    "一致するメトリクスがないため、構造化クエリへルーティングします。",
  "Ontology Edge Filter": "オントロジーエッジ絞り込み",
  "Ontology Resolved": "オントロジー解決",
  "Ontology context loaded.": "オントロジーコンテキストを読み込みました。",
  "Ontop could not translate SPARQL to SQL.":
    "Ontop は SPARQL を SQL に変換できませんでした。",
  "The VKG still serves {vkgVersion}; the ontology is {ontologyVersion}.":
    "VKG はまだ {vkgVersion} を提供しています。オントロジーは {ontologyVersion} です。",
  "Ontop could not translate SPARQL to SQL: {reason}.":
    "Ontop は SPARQL を SQL に変換できませんでした: {reason}。",
  "Ontop could not translate the SPARQL to SQL":
    "Ontop は SPARQL を SQL に変換できませんでした",
  "Open full trace": "完全なトレースを開く",
  Other: "その他",
  "Parallel retrieval": "並列検索",
  "Parallel retrieval complete.": "並列検索が完了しました。",
  "Parallel retrieval.": "並列検索を実行しました。",
  "Parsed clean.": "正常に解析しました。",
  "Passed.": "通過しました。",
  "Planning approach": "進め方を計画中",
  "Present Edges Discovered": "既存エッジを検出",
  "Processing trace ({count} step)": "処理トレース（{count} ステップ）",
  "Processing trace ({count} steps)": "処理トレース（{count} ステップ）",
  Query: "クエリ",
  "Query embedded.": "クエリを埋め込みました。",
  "Query executed.": "クエリを実行しました。",
  "Question matched {count} metric, so it is ambiguous for the single-metric path; routing to structured query.":
    "質問が {count} 件のメトリクスに一致し、単一メトリクス経路では曖昧なため、構造化クエリへルーティングします。",
  "Question matched {count} metrics, so it is ambiguous for the single-metric path; routing to structured query.":
    "質問が {count} 件のメトリクスに一致し、単一メトリクス経路では曖昧なため、構造化クエリへルーティングします。",
  "Relevance: {score}%": "関連度: {score}%",
  "Reload page": "ページを再読み込み",
  Resolution: "解決方法",
  "Resolved to {metric} ({source}, confidence {confidence}).":
    "{metric} に解決しました（{source}、信頼度 {confidence}）。",
  "Resolving query": "クエリを解決中",
  "Resolving query · {step}": "クエリを解決中 · {step}",
  "Response Assemble": "応答構築",
  "Response synthesized.": "応答を合成しました。",
  Retried: "再試行済み",
  Retrieve: "検索",
  "Retrieved {count} document chunk(s) via {strategy}.":
    "{strategy} で文書チャンクを {count} 件取得しました。",
  "Retrieved {count} document chunk(s).":
    "文書チャンクを {count} 件取得しました。",
  "Result rows validated against rules.":
    "結果行をルールに対して検証しました。",
  "Retry SPARQL translation": "SPARQL 変換を再試行",
  "Retry attempted.": "再試行しました。",
  "Retry failed — {reason}.": "再試行に失敗しました — {reason}。",
  Retrying: "再試行中",
  "Retrying translation": "変換を再試行中",
  "Returned no rows with low confidence{confidence} — trying another approach.":
    "結果が 0 行で信頼度も低いため{confidence}、別の方法を試します。",
  "The query matched no mapping in the ontology, so it carried no data — trying another approach.":
    "クエリがオントロジーのどのマッピングにも一致せず、データを含んでいなかったため、別の方法を試します。",
  "Route intent": "意図をルーティング",
  "Routing query": "クエリをルーティング中",
  "Checking each record's report": "各レコードのレポートを確認中",
  "Finding relevant documents": "関連するドキュメントを検索中",
  "Fetching the governed metric": "管理対象メトリクスを取得中",
  "Running a first query": "最初のクエリを実行中",
  "Reading documents": "ドキュメントを読み込み中",
  "Gathering first results": "最初の結果を収集中",
  "Check reports": "レポートを確認",
  "Find documents": "ドキュメントを検索",
  "Step {n}: {question}": "ステップ {n}: {question}",
  "Database query {id}": "データベースクエリ {id}",
  "No text for this source.": "このソースにはテキストがありません。",
  "Source {number}": "ソース {number}",
  "Source not kept in a restored chat":
    "復元したチャットにはこのソースが保存されていません",
  "Run the question again to see its sources.":
    "ソースを確認するには、もう一度質問してください。",
  Routing: "ルーティング",
  "Run query": "クエリを実行",
  "Running a custom query": "カスタムクエリを実行中",
  "Running knowledge graph query": "ナレッジグラフクエリを実行中",
  "Running query": "クエリを実行中",
  "SPARQL generated.": "SPARQL を生成しました。",
  "SQL Firewall": "SQL ファイアウォール",
  "SQL firewall blocked the query — {reason}.":
    "SQL ファイアウォールがクエリをブロックしました — {reason}。",
  "SQL firewall blocked the query.":
    "SQL ファイアウォールがクエリをブロックしました。",
  "SQL firewall passed — query is a safe read-only SELECT.":
    "SQL ファイアウォールを通過しました — 安全な読み取り専用 SELECT です。",
  "SQL firewall passed.": "SQL ファイアウォールを通過しました。",
  "SQL generated ({details}).": "SQL を生成しました（{details}）。",
  "SQL generated.": "SQL を生成しました。",
  "Searching knowledge base": "ナレッジベースを検索中",
  "Searching knowledge sources": "ナレッジソースを検索中",
  "Searching metric catalog": "メトリクスカタログを検索中",
  Select: "選択",
  "Select a response to view its rationale.":
    "根拠を表示する応答を選択してください。",
  "Selecting applicable tools": "適用可能なツールを選択中",
  "Show less": "折りたたむ",
  "Show more": "さらに表示",
  "Show trace": "トレースを表示",
  "Showing {shown} of {total} rows": "{total} 行中 {shown} 行を表示",
  "Something went wrong": "問題が発生しました",
  "Sql Authorize": "SQL 認可",
  "Sql Execute": "SQL 実行",
  "Sql Failed": "SQL 失敗",
  "Sql Vote": "SQL 投票",
  "Vote across SQL candidates": "SQL 候補で投票",
  "{votes} of {k} SQL candidates agreed on the result.":
    "{k} 件の SQL 候補のうち {votes} 件の結果が一致しました。",
  "Vote skipped: not enough time left before the deadline.":
    "期限までの時間が足りないため、投票をスキップしました。",
  "SQL candidates compared.": "SQL 候補を比較しました。",
  "Sql Firewall": "SQL ファイアウォール",
  "Sql Generate": "SQL 生成",
  "Strategy Selected": "戦略選択",
  "Strategy abandoned; trying another approach.":
    "戦略を中止し、別の方法を試します。",
  "Strategy selected": "戦略を選択",
  "Strategy selected.": "戦略を選択しました。",
  "Stop Signals": "停止シグナル",
  "Subquestion Start": "サブクエスチョン開始",
  "Subquestion Stop": "サブクエスチョン終了",
  "Sufficiency Confidence Hold": "信頼度不足による保留",
  "Supporting content ({count})": "参考コンテンツ（{count} 件）",
  Synthesize: "合成",
  "Synthesize response": "応答を合成",
  "Synthesizing answer": "回答を合成中",
  "Table name for row {row}": "{row} 行目のテーブル名",
  "Tables: {tables}": "テーブル: {tables}",
  "The SPARQL the LLM emitted (Tier 2) and the SQL {engine} executed.":
    "LLM が生成した SPARQL（Tier 2）と、{engine}が実行した SQL。",
  "The SPARQL the LLM emitted (Tier 2), executed directly against the graph.":
    "LLM が生成した SPARQL（Tier 2）。グラフに対して直接実行されました。",
  "The SQL {engine} executed.": "{engine}が実行した SQL。",
  "Thinking...": "考えています...",
  "Tier 1 — Metric Match": "Tier 1 — メトリクス照合",
  "Tier 2 — Structured Query": "Tier 2 — 構造化クエリ",
  "Tier 2 — Structured Query ({strategies})":
    "Tier 2 — 構造化クエリ（{strategies}）",
  "Tier 2.5 — Structured Query": "Tier 2.5 — 構造化クエリ",
  "Tier 3 — Knowledge Retrieval": "Tier 3 — ナレッジ検索",
  "Timed out": "タイムアウト",
  "Tool: {tool}": "ツール: {tool}",
  "Tools Gated": "ツール選別",
  "Trace step: {step}": "トレースステップ: {step}",
  "Translate SPARQL → SQL": "SPARQL → SQL に変換",
  "Translated SPARQL to SQL.": "SPARQL を SQL に変換しました。",
  "Translated to SQL ({details}).": "SQL に変換しました（{details}）。",
  "Translating SPARQL to SQL": "SPARQL を SQL に変換中",
  "Translating to SPARQL": "SPARQL に変換中",
  "Traversing knowledge graph": "ナレッジグラフを探索中",
  "Try one of the sample prompts below, or type your own question.":
    "以下のサンプルプロンプトを選ぶか、質問を入力してください。",
  "Trying a different approach": "別の方法を試行中",
  "Unknown source": "不明なソース",
  "VKG strategy abandoned.": "VKG 戦略を中止しました。",
  "VKG strategy failed": "VKG 戦略に失敗",
  "Validate SPARQL": "SPARQL を検証",
  "Validating query": "クエリを検証中",
  "Validation error": "検証エラー",
  "Validation error: {error}": "検証エラー: {error}",
  "Vector Search": "ベクトル検索",
  "Vector search": "ベクトル検索",
  "Vkg Authorize": "VKG 認可",
  "Vkg Compile": "VKG コンパイル",
  "Vkg Context": "VKG コンテキスト",
  "Vkg Execute": "VKG 実行",
  "Vkg Failed": "VKG 失敗",
  "Vkg Firewall": "VKG ファイアウォール",
  "Vkg Retry": "VKG 再試行",
  "Vkg Translate": "VKG 変換",
  "Vkg Validate": "VKG 検証",
  Warning: "警告",
  "Working on a sub-question": "サブクエスチョンを処理中",
  "Zero compute consumed. Boundary checks: namespace regex, query length, character allowlist.":
    "コンピュートは消費されていません。境界チェック: 名前空間の正規表現、クエリ長、許可文字。",
  "a metric": "メトリクス",
  "assistant message": "アシスタントのメッセージ",
  "confidence {confidence}": "信頼度 {confidence}",
  "dialect {dialect}": "方言 {dialect}",
  exact: "完全一致",
  "firewall check failed": "ファイアウォールチェックに失敗しました",
  "generated SQL was not a safe SELECT":
    "生成された SQL は安全な SELECT ではありませんでした",
  "no matching tables found": "一致するテーブルが見つかりませんでした",
  "query execution failed": "クエリの実行に失敗しました",
  "tables: {tables}": "テーブル: {tables}",
  "the JDBC engine": "JDBC エンジン",
  "the generated SQL was not a safe read-only SELECT":
    "生成された SQL は安全な読み取り専用 SELECT ではありませんでした",
  "the graph store did not respond in time":
    "グラフストアが時間内に応答しませんでした",
  "the model returned no SQL": "モデルが SQL を返しませんでした",
  "the query engine": "クエリエンジン",
  "the request timed out": "リクエストがタイムアウトしました",
  "the search backend was unavailable":
    "検索バックエンドを利用できませんでした",
  "user message": "ユーザーのメッセージ",
  "{classes} classes, {properties} properties pulled from the published ontology.":
    "公開済みオントロジーからクラス {classes} 件、プロパティ {properties} 件を取得しました。",
  "{count} chunks retrieved.": "チャンクを {count} 件取得しました。",
  "{count} entities found.": "エンティティが {count} 件見つかりました。",
  "{count} items retrieved.": "項目を {count} 件取得しました。",
  "{count} items.": "{count} 件。",
  "{count} source cited": "{count} 件のソースを引用",
  "{count} sources cited": "{count} 件のソースを引用",
  "{count} sources in parallel": "{count} 件のソースを並列検索",
  "{count} sources in parallel.": "{count} 件のソースを並列検索しました。",
  "{duration} wall": "実時間 {duration}",
  "{duration}ms": "{duration}ms",
  "{duration}ms wall": "実時間 {duration}ms",
  "{input} → {output} tokens.": "{input} → {output} トークン。",
  "{items}, +{count} more": "{items}、ほか {count} 件",
  "{label}: {status}": "{label}: {status}",
  "{rows} row(s) returned from {tables}.":
    "{tables} から {rows} 行を返しました。",
  "{rows} row(s) returned.": "{rows} 行を返しました。",
  "~{duration} saved by running in parallel":
    "並列実行により約 {duration} 短縮",
  "More info": "詳細情報",
  "runtime-config.json must have region, authority, and clientId.":
    "runtime-config.json には region、authority、clientId が必要です。",
  "No runtime-config.json detected": "runtime-config.json が見つかりません。",
  "An unexpected error occurred.": "予期しないエラーが発生しました。",
  "Unavailable — the namespace could not be loaded. Reload the page to retrieve it.":
    "取得できません — 名前空間を読み込めませんでした。ページを再読み込みして取得してください。",
  "Unavailable — this namespace carries no External ID, so the role's trust policy cannot be bound to it. Report this to the operator of this deployment.":
    "取得できません — この名前空間には外部 ID がないため、ロールの信頼ポリシーを名前空間に紐付けられません。このデプロイの運用者に報告してください。",
  "this deployment's resource prefix followed by '{segment}'":
    "このデプロイのリソースプレフィックスに '{segment}' を続けた文字列",
  "Credential access role ARN is required, and the role's name must start with {prefix} — the assume grant is scoped to that prefix.":
    "認証情報アクセスロール ARN は必須です。ロール名は {prefix} で始める必要があります — AssumeRole の許可はこのプレフィックスに限定されています。",
  "Role name must start with '{prefix}'. This deployment's sts:AssumeRole grant is scoped to that prefix, so a role named anything else is denied however it is configured. The role's account is unconstrained.":
    "ロール名は '{prefix}' で始める必要があります。このデプロイの sts:AssumeRole の許可はこのプレフィックスに限定されているため、それ以外の名前のロールは設定にかかわらず拒否されます。ロールのアカウントに制約はありません。",
  "Workspace hostname is required.": "ワークスペースのホスト名は必須です。",
  "Must be a lowercase Databricks workspace host ending in cloud.databricks.com, azuredatabricks.net, or gcp.databricks.com.":
    "cloud.databricks.com、azuredatabricks.net、gcp.databricks.com のいずれかで終わる小文字の Databricks ワークスペースホストを指定してください。",
  "HTTP path is required.": "HTTP パスは必須です。",
  "Must be the warehouse's HTTP path: /sql/1.0/warehouses/ID (or /sql/1.0/endpoints/ID).":
    "ウェアハウスの HTTP パスを指定してください: /sql/1.0/warehouses/ID（または /sql/1.0/endpoints/ID）。",
  "Unity Catalog catalog is required.": "Unity Catalog のカタログは必須です。",
  "Must be a SQL identifier: a letter or underscore, then letters, digits, or underscores.":
    "SQL 識別子を指定してください: 先頭は英字またはアンダースコア、以降は英字、数字、アンダースコアです。",
  "Unity Catalog schema is required.": "Unity Catalog のスキーマは必須です。",
  "Credential secret ARN is required.": "認証情報シークレット ARN は必須です。",
  "Must be a Secrets Manager secret ARN: arn:aws:secretsmanager:REGION:ACCOUNT:secret:NAME":
    "Secrets Manager シークレット ARN を指定してください: arn:aws:secretsmanager:REGION:ACCOUNT:secret:NAME",
  "Connect one Unity Catalog schema on a Databricks SQL Warehouse. Nothing to deploy — Context Ontology Accelerator operates the connector; you supply the warehouse, the credential secret, and the role that reads it.":
    "Databricks SQL Warehouse 上の Unity Catalog スキーマを 1 つ接続します。デプロイは不要です — コネクタは Context Ontology Accelerator が運用し、ウェアハウス、認証情報シークレット、それを読み取るロールを指定します。",
  "Optional. For a Glue catalog in another account, the IAM role Context Ontology Accelerator assumes to read catalog metadata. Its name must start with {prefix}, and its trust policy must require the External ID below.":
    "任意。別アカウントの Glue カタログのメタデータを読み取るために Context Ontology Accelerator が引き受ける IAM ロールです。名前は {prefix} で始め、信頼ポリシーで下記の外部 ID を必須にしてください。",
  "Optional. For a credential secret in another account, the IAM role Context Ontology Accelerator assumes to read it. Its name must start with {prefix}, and its trust policy must require the External ID below.":
    "任意。別アカウントの認証情報シークレットを読み取るために Context Ontology Accelerator が引き受ける IAM ロールです。名前は {prefix} で始め、信頼ポリシーで下記の外部 ID を必須にしてください。",
  "Name the warehouse to read and the credential Context Ontology Accelerator may read it with.":
    "読み取るウェアハウスと、Context Ontology Accelerator がその読み取りに使う認証情報を指定します。",
  "My Databricks Warehouse": "My Databricks Warehouse",
  "SQL Warehouse": "SQL Warehouse",
  "Workspace hostname": "ワークスペースのホスト名",
  "The workspace's server hostname, without a scheme or path. AWS, Azure, and GCP workspaces are all accepted.":
    "ワークスペースのサーバーホスト名です。スキームやパスは含めません。AWS、Azure、GCP のワークスペースに対応します。",
  "A PrivateLink-only workspace is not reachable: the connector runs outside your VPC.":
    "PrivateLink 専用のワークスペースには接続できません。コネクタはお客様の VPC の外で動作します。",
  "HTTP path": "HTTP パス",
  "Copy it from the warehouse's Connection details tab. The Databricks analogue of a port — it selects which warehouse this source queries.":
    "ウェアハウスの「Connection details」タブからコピーします。Databricks でポートに相当する値で、このデータソースがクエリするウェアハウスを選びます。",
  "Keep the warehouse running, or make its auto-stop window match how often you expect questions: a stopped warehouse turns the first query into a resume, seconds on serverless and minutes on classic or pro.":
    "ウェアハウスを起動したままにするか、自動停止までの時間を質問の頻度に合わせてください。停止中のウェアハウスでは最初のクエリで再開が発生し、サーバーレスでは数秒、クラシックまたはプロでは数分かかります。",
  "Unity Catalog catalog": "Unity Catalog のカタログ",
  "Unity Catalog schema": "Unity Catalog のスキーマ",
  "The single schema this source exposes. A catalog with several schemas is onboarded once per schema.":
    "このデータソースが公開する 1 つのスキーマです。複数のスキーマを持つカタログは、スキーマごとに登録します。",
  "Every table must be SELECT-able by this credential. Visibility in information_schema comes from BROWSE or USE SCHEMA, so a table that is discovered is not necessarily one that can be read — and it would fail only when a question reaches it.":
    "すべてのテーブルがこの認証情報で SELECT できる必要があります。information_schema での可視性は BROWSE または USE SCHEMA で決まるため、検出されたテーブルが読み取れるとは限りません — 読み取れないテーブルは、質問がそのテーブルに到達したときに初めて失敗します。",
  "Credential access": "認証情報へのアクセス",
  'AWS Secrets Manager secret holding the Databricks credential, in this deployment\'s Region. Its JSON shape selects the authentication mode: {"token": "…"} for a personal access token, {"client_id": "…", "client_secret": "…"} for OAuth machine-to-machine.':
    'Databricks の認証情報を保持する、このデプロイのリージョンの AWS Secrets Manager シークレットです。JSON の形で認証方式が決まります: 個人用アクセストークンは {"token": "…"}、OAuth マシン間認証は {"client_id": "…", "client_secret": "…"} です。',
  "Machine-to-machine is the recommendation: a personal access token carries a user's identity and expires on a schedule you may not control.":
    "マシン間認証を推奨します。個人用アクセストークンはユーザーの ID に紐付き、管理できない周期で失効することがあります。",
  "Credential access role ARN": "認証情報アクセスロール ARN",
  "Required. The IAM role Context Ontology Accelerator assumes to read the secret above — it holds no Secrets Manager permission of its own, so there is no fallback. The role's name must start with {prefix}, and its trust policy must require the External ID below. Any AWS account, including this one.":
    "必須。上記のシークレットを読み取るために Context Ontology Accelerator が引き受ける IAM ロールです — Context Ontology Accelerator 自身は Secrets Manager の権限を持たないため、代替手段はありません。ロール名は {prefix} で始め、信頼ポリシーで下記の外部 ID を必須にしてください。このアカウントを含め、どの AWS アカウントのロールでも指定できます。",
  "Enrichment progress": "エンリッチメントの進捗",
  "{processed} of {total} tables processed":
    "{total} テーブル中 {processed} 件を処理済み",
  "Tables already reviewed count as processed without being regenerated.":
    "レビュー済みのテーブルは再生成せずに処理済みとして数えます。",
  "A filter had no effect on the last scan":
    "前回のスキャンで効果がなかったフィルターがあります",
  "Failed to load tables": "テーブルを読み込めませんでした",
  "The table list could not be retrieved.":
    "テーブル一覧を取得できませんでした。",
  "The list below is partial.": "以下の一覧は一部のみです。",
  "{count} relationship pending review":
    "レビュー待ちのリレーションシップ {count} 件",
  "{count} relationships pending review":
    "レビュー待ちのリレーションシップ {count} 件",
  "Still loading tables — the list below is incomplete.":
    "テーブルを読み込み中です — 以下の一覧はまだ不完全です。",
  "Credential access role (assumed to read the secret)":
    "認証情報アクセスロール（シークレットの読み取り時に引き受け）",
  "Credential secret (read through that role)":
    "認証情報シークレット（上記ロール経由で読み取り）",
  Trigger: "トリガー",
  "Automatically re-scan this source on a recurring cadence to pick up upstream schema changes. Unchanged tables keep their enrichment and review status.":
    "このデータソースを定期的に自動で再スキャンし、上流のスキーマ変更を取り込みます。変更のないテーブルはエンリッチメントとレビューの状態を保持します。",
  "Automatic rescans": "自動再スキャン",
  "Rescan schedule saved.": "再スキャンのスケジュールを保存しました。",
  "Enable scheduled rescans": "スケジュールによる再スキャンを有効にする",
  "Schedule expression": "スケジュール式",
  "EventBridge expression, e.g. rate(1 day) or cron(0 3 * * ? *).":
    "EventBridge の式です。例: rate(1 day)、cron(0 3 * * ? *)。",
  Timezone: "タイムゾーン",
  "IANA timezone for cron evaluation (e.g. America/New_York).":
    "cron の評価に使う IANA タイムゾーンです（例: America/New_York）。",
  "Save schedule": "スケジュールを保存",
  "Could not change event-driven rescans":
    "イベント駆動の再スキャンを変更できませんでした",
  "Event-driven rescans": "イベント駆動の再スキャン",
  "Re-scan automatically when this source's Glue Data Catalog changes (new/changed tables). Bursts are coalesced.":
    "このデータソースの Glue Data Catalog が変更されたとき（テーブルの追加・変更）に自動で再スキャンします。短時間に続いた変更はまとめて処理します。",
  "Re-scan on Glue catalog changes": "Glue カタログの変更時に再スキャン",
  "Press Enter to add. Pre-filled terms may be AI-generated; saving replaces the whole list.":
    "Enter キーで追加します。入力済みの語は AI 生成の場合があります。保存すると一覧全体が置き換わります。",
  "Clear all synonyms": "同義語をすべてクリア",
  "Clear all": "すべてクリア",
  "Graph evidence": "グラフの根拠",
  "A re-scanned source has an out-of-date induction":
    "再スキャンしたデータソースの誘導が古くなっています",
  "Re-scanned and re-approved since their last induction:":
    "前回の誘導以降に再スキャン・再承認されたデータソース:",
  ". That induction no longer matches the current source.":
    "。その誘導は現在のデータソースと一致しなくなっています。",
  "A pending induction predates a re-scan":
    "保留中の誘導は再スキャンより前のものです",
  "You have a pending induction for:": "保留中の誘導があるデータソース:",
  ". The source was re-scanned and re-approved after you triggered that induction.":
    "。このデータソースは、その誘導を開始した後に再スキャン・再承認されました。",
  // Ontology versions: publish on accept, deploy and roll back.
  "Deploy immediately": "すぐにデプロイ",
  "Deploy it from {versions}.": "{versions}からデプロイしてください。",
  "Deployment started. Follow it in {versions}.":
    "デプロイを開始しました。進行状況は{versions}で確認できます。",
  "Deployment requested. Check {versions} for its status.":
    "デプロイを要求しました。状態は{versions}で確認してください。",
  "Waiting for the deployment to start…": "デプロイの開始を待っています…",
  "Version {version} was published but not deployed":
    "バージョン {version} は公開されましたが、デプロイされていません",
  "Deploying would break governed metrics: {names}. Review the impact, then open this version from {versions} and deploy it.":
    "デプロイするとガバナンス対象のメトリクスが壊れます: {names}。影響を確認してから、{versions}からこのバージョンを開いてデプロイしてください。",
  "Another deployment was running. When it finishes, open this version from {versions} and deploy it.":
    "別のデプロイが実行中でした。完了したら、{versions}からこのバージョンを開いてデプロイしてください。",
  "The deployment could not start: {reason}.":
    "デプロイを開始できませんでした: {reason}。",
  "The deployment could not start: {reason}. Open this version from {versions} and deploy it again.":
    "デプロイを開始できませんでした: {reason}。{versions}からこのバージョンを開いて、もう一度デプロイしてください。",
  Versions: "バージョン",
  Version: "バージョン",
  Published: "公開済み",
  "Publishing…": "公開中…",
  "Publish failed": "公開に失敗",
  Deployed: "デプロイ済み",
  "Deploying…": "デプロイ中…",
  "Partially deployed: redeploy to finish":
    "一部のみデプロイ済み: 再デプロイして完了してください",
  "Deploy failed": "デプロイに失敗",
  "Deploy v{version}": "v{version} をデプロイ",
  "Redeploy v{version}": "v{version} を再デプロイ",
  "Roll back to v{version}": "v{version} にロールバック",
  Done: "完了",
  "In progress": "実行中",
  "Not started": "未開始",
  "Could not check deployment impact": "デプロイの影響を確認できませんでした",
  "The deployment impact could not be checked.":
    "デプロイの影響を確認できませんでした。",
  "Checking deployment impact…": "デプロイの影響を確認中…",
  "A deployment is running": "デプロイを実行中です",
  "Governed metrics that your role cannot see":
    "このロールでは表示できないガバナンス対象メトリクス",
  "Hidden because it may name governed metrics that your role cannot see.":
    "このロールでは表示できないガバナンス対象メトリクスが含まれている可能性があるため、表示していません。",
  "Deploying would break governed metrics that your role cannot see. Someone who can see them has to deploy this version.":
    "デプロイすると、このロールでは表示できないガバナンス対象メトリクスが壊れます。それらを表示できるユーザーがこのバージョンをデプロイする必要があります。",
  "This deploy breaks governed metrics that your role cannot see.":
    "このデプロイは、このロールでは表示できないガバナンス対象メトリクスを壊します。",
  "This deploy would break them, and acknowledging needs each one. Someone who can see them has to deploy this version.":
    "このデプロイはそれらを壊します。確認には各メトリクスを指定する必要があるため、それらを表示できるユーザーがこのバージョンをデプロイする必要があります。",
  "Acknowledge the metrics this deploy breaks first.":
    "先に、このデプロイで壊れるメトリクスを確認してください。",
  "Could not load versions": "バージョンを読み込めませんでした",
  "Redeploy required": "再デプロイが必要です",
  "Loading versions": "バージョンを読み込み中",
  "No versions yet. Accepting a proposal publishes version 1.":
    "バージョンはまだありません。提案を承認するとバージョン 1 が公開されます。",
  Retired: "廃止",
  "Existing ontology": "既存のオントロジー",
  Proposal: "提案",
  Changes: "変更",
  "Could not load version details": "バージョンの詳細を読み込めませんでした",
  "Close dialog": "ダイアログを閉じる",
  "{count} governed metric will lose its linked class":
    "ガバナンス対象のメトリクス {count} 件がリンク先のクラスを失います",
  "{count} governed metrics will lose their linked class":
    "ガバナンス対象のメトリクス {count} 件がリンク先のクラスを失います",
  "These metrics stay defined but point at classes v{version} no longer contains.":
    "これらのメトリクスは定義されたまま残りますが、v{version} に含まれなくなったクラスを参照します。",
  "Removed class": "削除されるクラス",
  "I understand these metrics will break":
    "これらのメトリクスが壊れることを理解しました",
  // Versions tab: deployment alerts, the version list, a version's details
  // and Download all (.zip).
  "No changes": "変更なし",
  "by {user}": "公開者: {user}",
  "Partially deployed": "一部のみデプロイ済み",
  "Nothing is served: the ontology was deleted, so its versions are retired.":
    "何も提供されていません。オントロジーが削除されたため、そのバージョンは廃止されています。",
  "v{version} belongs to a deleted ontology and cannot be deployed.":
    "v{version} は削除されたオントロジーのバージョンのため、デプロイできません。",
  "Only a published version can be deployed.":
    "デプロイできるのは公開済みのバージョンだけです。",
  "Deploying v{version}": "v{version} をデプロイ中",
  "Deployment steps": "デプロイの手順",
  "Deployment of v{version} failed": "v{version} のデプロイに失敗しました",
  "v{version} is deployed": "v{version} をデプロイしました",
  "This version is still publishing. Its changes and files appear when it is published.":
    "このバージョンはまだ公開中です。公開されると変更とファイルが表示されます。",
  "No reason was recorded.": "理由は記録されていません。",
  Kind: "種別",
  IRI: "IRI",
  "Find changes": "変更を検索",
  "Filter changes": "変更を絞り込む",
  Clear: "クリア",
  "Filter by change": "変更の種類で絞り込む",
  "Filter by kind": "種別で絞り込む",
  "All changes": "すべての変更",
  "All kinds": "すべての種別",
  "No changes compared with v{version}.": "v{version} からの変更はありません。",
  "No changes match the filter.": "フィルターに一致する変更はありません。",
  "Clear filter": "フィルターをクリア",
  "Copy IRI": "IRI をコピー",
  "IRI copied": "IRI をコピーしました",
  "Failed to copy IRI": "IRI をコピーできませんでした",
  "Download all (.zip)": "すべてダウンロード（.zip）",
  "Download one file": "ファイルを 1 つダウンロード",
  "Opens in a new tab": "新しいタブで開きます",
  "Preparing download": "ダウンロードを準備中",
  "Only a published version has files to download.":
    "ダウンロードできるファイルがあるのは公開済みのバージョンだけです。",
  "Downloaded {name}.": "{name} をダウンロードしました。",
  "Could not download {name}": "{name} をダウンロードできませんでした",
  "Could not download {file}: {reason}":
    "{file} をダウンロードできませんでした: {reason}",
  "{file} has {received} bytes, but the manifest lists {expected}.":
    "{file} は {received} バイトですが、マニフェストには {expected} バイトと記載されています。",
  "{file} does not match the SHA-256 in the manifest.":
    "{file} はマニフェストの SHA-256 と一致しません。",
  "Could not prepare the download: {reason}":
    "ダウンロードを準備できませんでした: {reason}",
  "You can still download each file from the menu next to Download all (.zip).":
    "各ファイルは「すべてダウンロード（.zip）」の横のメニューから個別にダウンロードできます。",
  Mappings: "マッピング",
  Value: "値",
  // Ontology designer
  "no version": "バージョンなし",
  "v{version}": "v{version}",
  "Add a subclass of {label}": "{label} のサブクラスを追加",
  "Add a relationship from {label}": "{label} からのリレーションシップを追加",
  "Rename {label}": "{label} の名前を変更",
  "Delete {label}": "{label} を削除",
  "Merge classes": "クラスを統合",
  "The draft is already built on the newest version.":
    "ドラフトはすでに最新バージョンをベースにしています。",
  "Accepted.": "承認しました。",
  "Accept failed. Accept again to retry.":
    "承認に失敗しました。もう一度承認して再試行してください。",
  "Accept is still running after 5 minutes; refresh the page to check.":
    "5 分経過しても承認処理が続いています。ページを更新して確認してください。",
  "Could not load the designer draft":
    "デザイナーのドラフトを読み込めませんでした",
  "Proposal {id}": "提案 {id}",
  "This proposal is not open in the Ontology designer.":
    "この提案はオントロジーデザイナーで開かれていません。",
  "It is {status}. Only a pending or updated proposal, or one whose accept failed, opens in the Ontology designer.":
    "この提案の状態は「{status}」です。オントロジーデザイナーで開けるのは、レビュー待ちまたは更新済みの提案か、承認に失敗した提案だけです。",
  "Open in Ontology designer": "オントロジーデザイナーで開く",
  "{count} classes selected": "{count} 件のクラスを選択中",
  "Delete selected": "選択項目を削除",
  "Merge…": "統合…",
  "Could not load the term": "用語を読み込めませんでした",
  "{revision}, {count} class": "{revision}、{count} クラス",
  "{revision}, {count} classes": "{revision}、{count} クラス",
  "Back to proposal": "提案に戻る",
  Undo: "元に戻す",
  Redo: "やり直す",
  History: "履歴",
  Accept: "承認",
  // The designer's header toolbar, and the side panel beside the graph
  "Designer actions": "デザイナーのアクション",
  "Nothing to undo.": "元に戻す変更はありません。",
  "Nothing to redo.": "やり直す変更はありません。",
  "This proposal is being accepted.": "この提案は承認中です。",
  "Hide side panel": "サイドパネルを非表示",
  "Show side panel": "サイドパネルを表示",
  "Resize the side panel": "サイドパネルのサイズを変更",
  "This proposal is {status}; its draft is read-only.":
    "この提案の状態は「{status}」のため、ドラフトは読み取り専用です。",
  "A newer version was published": "新しいバージョンが公開されました",
  Inspector: "インスペクター",
  Merge: "統合",
  "Relationship label": "リレーションシップのラベル",
  "Properties that use the class": "このクラスを使用するプロパティ",
  "Keep them": "保持する",
  "Remove the class from their domain or range. Their table mappings are removed with the class.":
    "プロパティのドメインまたは範囲からこのクラスを外します。プロパティのテーブルへのマッピングもクラスと一緒に削除されます。",
  "Delete them": "削除する",
  "Delete them and their mappings too.":
    "プロパティとそのマッピングも削除します。",
  "The other class's references move to it and its labels become alternative labels.":
    "もう一方のクラスへの参照はこのクラスに移り、そのラベルは代替ラベルになります。",
  "Some changes do not apply to the newest version":
    "一部の変更を最新バージョンに適用できません",
  "Exact match": "完全一致",
  "Close match": "近似一致",
  "No grounding": "グラウンディングなし",
  "Select a class in the graph, or find one below, to inspect and edit it.":
    "グラフでクラスを選択するか下で検索すると、内容を確認して編集できます。",
  "Find a class to inspect": "確認するクラスを検索",
  "Find a class to inspect…": "確認するクラスを検索…",
  "This term is read-only here: the draft cannot change, or the term belongs to another ontology.":
    "この用語はここでは読み取り専用です。ドラフトを変更できないか、用語が別のオントロジーに属しています。",
  "Language: {lang}": "言語: {lang}",
  "Change IRI": "IRI を変更",
  "New IRI": "新しい IRI",
  Parents: "親クラス",
  "Remove parent {label}": "親クラス {label} を削除",
  "Add parent": "親クラスを追加",
  "Add a parent class…": "親クラスを追加…",
  "(anonymous datatype)": "（匿名のデータ型）",
  "(anonymous class)": "（匿名のクラス）",
  open: "制限なし",
  "Delete property {label}": "プロパティ {label} を削除",
  "Add attribute": "属性を追加",
  // The Inspector's sections, header and dialogs.
  "Delete class": "クラスを削除",
  "Delete attribute": "属性を削除",
  "Delete relationship": "リレーションシップを削除",
  Hierarchy: "階層",
  "{count} parent": "親クラス {count} 件",
  "{count} parents": "親クラス {count} 件",
  "{count} subclass": "サブクラス {count} 件",
  "{count} subclasses": "サブクラス {count} 件",
  "Mappings ({count})": "マッピング（{count}）",
  "Exact match to {target}": "{target} に完全一致",
  "Close match to {target}": "{target} に近似一致",
  "Domain and range": "ドメインと範囲",
  "Domain and datatype": "ドメインとデータ型",
  "Change the IRI of {label}": "{label} の IRI を変更",
  "The draft and its mappings use the new IRI wherever they used the old one.":
    "ドラフトとそのマッピングでは、古い IRI を使っていた箇所すべてで新しい IRI が使われます。",
  "Use an IRI in this ontology's IRI space that the draft does not use yet.":
    "このオントロジーの IRI 空間にあり、ドラフトでまだ使われていない IRI を使ってください。",
  "Add an attribute to {label}": "{label} に属性を追加",
  "Attribute label": "属性のラベル",
  "This deletes the attribute {label} and any mappings of it from the draft. You can undo this.":
    "属性 {label} と、そのマッピングがあればマッピングもドラフトから削除します。この操作は元に戻せます。",
  "This deletes the relationship {label} and any mappings of it from the draft. You can undo this.":
    "リレーションシップ {label} と、そのマッピングがあればマッピングもドラフトから削除します。この操作は元に戻せます。",
  Grounding: "グラウンディング",
  "Grounding names the reference-ontology class this class stands for: an exact match is the same concept, a close match a similar one. The graph draws grounded classes apart from the ones that are not grounded.":
    "グラウンディングは、このクラスが表す参照オントロジーのクラスを示します。完全一致は同じ概念、近似一致は似た概念です。グラフでは、グラウンディング済みのクラスを未グラウンディングのクラスと区別して表示します。",
  "Grounding kind": "グラウンディングの種類",
  "Grounding target": "グラウンディング先",
  "Save grounding": "グラウンディングを保存",
  "Change domain": "ドメインを変更",
  "Change the domain class…": "ドメインのクラスを変更…",
  "Change range": "範囲を変更",
  "Change the range class…": "範囲のクラスを変更…",
  "Choose a datatype": "データ型を選択",
  "Change datatype": "データ型を変更",
  "The datatype follows column {column}.": "データ型は列 {column} に従います。",
  "Not mapped to a table": "テーブルにマッピングされていません",
  "Structured queries cannot use this term.":
    "構造化クエリではこの用語を使用できません。",
  "Structured queries can use this term only through a mapped class below it or equivalent to it.":
    "構造化クエリでは、テーブルにマッピングされた下位クラスまたは同等のクラスを通じてのみこの用語を使用できます。",
  Mapping: "マッピング",
  "(table {table})": "（テーブル {table}）",
  "(column {column})": "（列 {column}）",
  "(references {map})": "（{map} を参照）",
  "Type to search…": "検索する文字列を入力…",
  "Search failed. Edit the text to try again.":
    "検索に失敗しました。テキストを編集して再試行してください。",
  "Classes removed ({count})": "削除されるクラス（{count}）",
  "Relationships removed ({count})": "削除されるリレーションシップ（{count}）",
  "Attributes removed ({count})": "削除される属性（{count}）",
  "and {count} more": "ほか {count} 件",
  "Renamed or merged ({count})": "名前の変更または統合（{count}）",
  "{from} merged into {to}": "{from} を {to} に統合",
  "{from} renamed to {to}": "{from} を {to} に名前変更",
  "This draft maps no table; structured queries are off after deploy.":
    "このドラフトはテーブルを 1 つもマッピングしていません。デプロイ後は構造化クエリが使えなくなります。",
  "Not answered by structured queries ({count})":
    "構造化クエリで回答できない用語（{count}）",
  "Removed from structured queries ({count})":
    "構造化クエリから外れる用語（{count}）",
  "Governed metrics this version breaks":
    "このバージョンで壊れるガバナンス対象のメトリクス",
  "{name} (uses {class})": "{name}（{class} を使用）",
  "An automatic deployment is held until you deploy this version from {versions} and acknowledge them.":
    "{versions}からこのバージョンをデプロイしてこれらを確認するまで、自動デプロイは保留されます。",
  "Refresh history": "履歴を更新",
  "Change history": "変更履歴",
  "Entries to show": "表示する項目",
  "Changes in effect": "有効な変更",
  "All entries": "すべての項目",
  "Showing {shown} of {count} loaded revision":
    "読み込んだ {count} 件のリビジョンのうち {shown} 件を表示",
  "Showing {shown} of {count} loaded revisions":
    "読み込んだ {count} 件のリビジョンのうち {shown} 件を表示",
  "No revisions.": "リビジョンはありません。",
  "No changes in effect among the loaded revisions.":
    "読み込んだリビジョンに有効な変更はありません。",
  "Revision {revision}, {author}, {time}":
    "リビジョン {revision}、{author}、{time}",
  "Revision {revision}, {author}": "リビジョン {revision}、{author}",
  "Show {count} more": "さらに {count} 件を表示",
  "Undone in revision {revision}.":
    "リビジョン {revision} で元に戻されました。",
  "Undone in revision {revision}. Redo can restore it.":
    "リビジョン {revision} で元に戻されました。やり直しで復元できます。",
  "Redone in revision {revision}.":
    "リビジョン {revision} でやり直されました。",
  // The lines of the change history, by the codes the engine sends.
  "Opened the draft on v{version}": "v{version} をベースにドラフトを開きました",
  "Opened the draft on no version": "バージョンなしでドラフトを開きました",
  "Undid revision {revision}": "リビジョン {revision} を元に戻しました",
  "Redid revision {revision}": "リビジョン {revision} をやり直しました",
  "Added class {label}": "クラス {label} を追加しました",
  "Renamed {term} to {label}": "{term} の名前を {label} に変更しました",
  "Changed the description of {term}": "{term} の説明を変更しました",
  "Changed the IRI of {term} to {newTerm}":
    "{term} の IRI を {newTerm} に変更しました",
  "Deleted class {term} (detach its properties)":
    "クラス {term} を削除しました（プロパティは保持）",
  "Deleted class {term} (delete its properties)":
    "クラス {term} を削除しました（プロパティも削除）",
  "Merged {source} into {target}": "{source} を {target} に統合しました",
  "Made {term} a subclass of {parent}":
    "{term} を {parent} のサブクラスにしました",
  "Removed {parent} from the parents of {term}":
    "{term} の親クラスから {parent} を外しました",
  "Added relationship {label} from {domain} to {range}":
    "{domain} から {range} へのリレーションシップ {label} を追加しました",
  "Added attribute {label} to {domain}":
    "{domain} に属性 {label} を追加しました",
  "Changed the {fields} of {term}": "{term} の{fields}を変更しました",
  // A history line's property fields, and how a list of them is joined.
  domain: "ドメイン",
  range: "範囲",
  label: "ラベル",
  comment: "説明",
  "{items}, {item}": "{items}、{item}",
  "Deleted property {term}": "プロパティ {term} を削除しました",
  "Removed the grounding of {term}": "{term} のグラウンディングを解除しました",
  "Grounded {term} to {target} (exact)":
    "{term} を {target} にグラウンディングしました（完全一致）",
  "Grounded {term} to {target} (close)":
    "{term} を {target} にグラウンディングしました（近似一致）",
  "Replaced the datatype {old} with {new}":
    "データ型 {old} を {new} に置き換えました",
  "Reverted a change": "変更を元に戻しました",
  // The warnings of a change, by the codes the engine sends.
  "{source} and {target} are mapped to tables {sourceTables} and {targetTables}; structured SQL will describe them as one table.":
    "{source} と {target} はそれぞれテーブル {sourceTables} と {targetTables} にマッピングされています。構造化 SQL では 1 つのテーブルとして記述されます。",
  "{property} is mapped from table {tables}; with the domain {domain}, SPARQL through the VKG no longer offers it on {mappedClass}, but NL-to-SQL still does.":
    "{property} はテーブル {tables} からマッピングされています。ドメインを {domain} にすると、VKG 経由の SPARQL では {mappedClass} で使えなくなりますが、NL-to-SQL では引き続き使えます。",
  "{property} is mapped by {map}; with the domain {domain}, SPARQL through the VKG no longer offers it on {mappedClass}, but NL-to-SQL still does.":
    "{property} は {map} でマッピングされています。ドメインを {domain} にすると、VKG 経由の SPARQL では {mappedClass} で使えなくなりますが、NL-to-SQL では引き続き使えます。",
  "{property} joins to {mappedClass} in the mapping; with the range {range}, SPARQL through the VKG no longer offers it as a join to {mappedClass}, but NL-to-SQL still does.":
    "{property} はマッピングで {mappedClass} に結合しています。範囲を {range} にすると、VKG 経由の SPARQL では {mappedClass} への結合として使えなくなりますが、NL-to-SQL では引き続き使えます。",
  "{property} is mapped through an IRI template, so the mapping cannot confirm its range {range}":
    "{property} は IRI テンプレートでマッピングされているため、範囲 {range} をマッピングで確認できません",
  "{deleted} was the domain of {property}, which is mapped from table {tables}; its domain is now {classes}.":
    "{deleted} は {property} のドメインでした。{property} はテーブル {tables} からマッピングされているため、ドメインは {classes} になりました。",
  "{deleted} was the domain of {property}, which is mapped by {map}; its domain is now {classes}.":
    "{deleted} は {property} のドメインでした。{property} は {map} でマッピングされているため、ドメインは {classes} になりました。",
  "{deleted} was the range of {property}, which joins to {classes} in the mapping; its range is now {classes}.":
    "{deleted} は {property} の範囲でした。{property} はマッピングで {classes} に結合しているため、範囲は {classes} になりました。",
  "Another class is also labelled '{label}': {iri}":
    "別のクラスにも同じラベル「{label}」が付いています: {iri}",
  "Another relationship is also labelled '{label}': {iri}":
    "別のリレーションシップにも同じラベル「{label}」が付いています: {iri}",
  "Another attribute is also labelled '{label}': {iri}":
    "別の属性にも同じラベル「{label}」が付いています: {iri}",
  "Load older revisions": "以前のリビジョンを読み込む",
  "Add subclass": "サブクラスを追加",
  "Add relationship": "リレーションシップを追加",
  Rename: "名前を変更",
  "Showing {shown} of {total} classes within two steps of {label} (more neighbours are hidden).":
    "{label} から 2 ステップ以内の {total} 件中 {shown} 件のクラスを表示しています（ほかの隣接クラスは非表示）。",
  "Showing {shown} of {total} classes within two steps of {label}.":
    "{label} から 2 ステップ以内の {total} 件中 {shown} 件のクラスを表示しています。",
  "Find a class": "クラスを検索",
  "Find a class to focus on…": "フォーカスするクラスを検索…",
  "Show all classes": "すべてのクラスを表示",
  "Double-click a class to focus on it.":
    "クラスをダブルクリックするとフォーカスします。",
  "This draft has more than {limit} classes, so the graph shows one class and its neighbours. Use Find a class to move around.":
    "このドラフトには {limit} 件を超えるクラスがあるため、グラフには 1 つのクラスとその隣接クラスだけを表示します。「クラスを検索」で移動できます。",
  "It starts on the class linked to the most other classes.":
    "最初は、つながっているほかのクラスが最も多いクラスを表示します。",
  "Actions for {label}": "{label} のアクション",
  "This proposal is open in the Ontology designer. The page was reloaded; review the draft and accept again.":
    "この提案はオントロジーデザイナーで開かれています。ページを再読み込みしました。ドラフトを確認してから再度承認してください。",
  "Continue in Ontology designer": "オントロジーデザイナーで続ける",
  "Editing in Ontology designer": "オントロジーデザイナーで編集中",
  "These edits cannot be saved: this proposal is open in the Ontology designer, which owns its draft. Refresh to discard them.":
    "これらの編集は保存できません。この提案はオントロジーデザイナーで開かれており、ドラフトはオントロジーデザイナーが管理しています。更新すると編集は破棄されます。",
  "Ontology designer": "オントロジーデザイナー",
  to: "接続先",
  from: "接続元",
  "Another change was applied first. The draft was reloaded; check it and try again.":
    "別の変更が先に適用されました。ドラフトを再読み込みしたので、内容を確認してもう一度お試しください。",
  "The request failed (HTTP {status}). Reload the page and try again.":
    "リクエストに失敗しました（HTTP {status}）。ページを再読み込みしてもう一度お試しください。",
  "You are not authorized to perform this action.":
    "この操作を実行する権限がありません。",
  new: "新規",
  "Revision {revision}, built on no version":
    "リビジョン {revision}（ベースのバージョンなし）",
  "Revision {revision}, built on v{version}":
    "リビジョン {revision}（v{version} ベース）",
  // Ontology designer assistant
  "A message is at most {max} characters.":
    "メッセージは {max} 文字以内で入力してください。",
  "Answer from the assistant": "アシスタントからの回答",
  Applied: "適用済み",
  "Applied in revision {revision}": "リビジョン {revision} で適用済み",
  "Apply all": "すべて適用",
  "Apply selected ({count})": "選択した項目を適用（{count}）",
  "Ask the assistant to review or change the draft… (Ctrl+Enter sends)":
    "ドラフトのレビューや変更をアシスタントに依頼…（Ctrl+Enter で送信）",
  Assistant: "アシスタント",
  "Change set": "変更セット",
  "Change set: {changes}": "変更セット: {changes}",
  Chat: "チャット",
  Discard: "破棄",
  Discarded: "破棄済み",
  "Not applied": "未適用",
  "Hide preview": "プレビューを非表示",
  "Message from {author}": "{author} からのメッセージ",
  "Message to the assistant": "アシスタントへのメッセージ",
  "Other change sets": "その他の変更セット",
  "Previewing a change set: green is added, orange changed and red removed.":
    "変更セットをプレビューしています。緑は追加、オレンジは変更、赤は削除を表します。",
  Send: "送信",
  "Context: {labels} (selected in the graph)":
    "コンテキスト: {labels}（グラフで選択）",
  "Context: {labels} (the first {max} of {count} selected in the graph)":
    "コンテキスト: {labels}（グラフで選択した {count} 件のうち最初の {max} 件）",
  "Remove the selected terms from the message":
    "選択した用語をメッセージから外す",
  "Show on graph": "グラフに表示",
  "Steps ({count})": "ステップ（{count}）",
  "The assistant is still working on the previous message.":
    "アシスタントはまだ前のメッセージを処理しています。",
  "The assistant is working": "アシスタントが処理中です",
  "The draft changed": "ドラフトが変更されました",
  "The draft is read-only.": "ドラフトは読み取り専用です。",
  "The turn ended early.": "応答が途中で終了しました。",
  "Working…": "処理中…",
  "“{change}” does not apply: {message}":
    "「{change}」を適用できません: {message}",
  // A role that reads a namespace but cannot change its ontology
  "Your role on this namespace does not allow this.":
    "この名前空間でのロールでは、この操作はできません。",
  "Your role on this namespace can read and query this draft, but not change it.":
    "この名前空間でのロールでは、このドラフトの参照とクエリはできますが、変更はできません。",
  "Your role on this namespace can read this proposal, but not change, validate, cancel or accept it.":
    "この名前空間でのロールでは、この提案を参照できますが、変更、検証、キャンセル、承認はできません。",
  "Your role on this namespace cannot deploy or roll back versions.":
    "この名前空間でのロールでは、バージョンのデプロイやロールバックはできません。",
  "Ontologies available for grounding. Your role on this namespace cannot load, upload or delete them.":
    "グラウンディングに利用できるオントロジーです。この名前空間でのロールでは、読み込み、アップロード、削除はできません。",
  // Ontology designer checks, queries and questions
  "Source tables": "ソーステーブル",
  "The draft maps no tables.": "ドラフトはテーブルをマッピングしていません。",
  "Not in the source catalog: {tables}": "ソースカタログにありません: {tables}",
  "{label} ({name})": "{label}（{name}）",
  "{count} attribute or relationship of a mapped class, or relationship into one, has no column or join behind it. Structured queries do not use it.":
    "マッピング済みクラスの属性またはリレーションシップと、マッピング済みクラスへのリレーションシップのうち、{count} 件には対応する列や結合がありません。構造化クエリでは使用されません。",
  "{count} attributes or relationships of mapped classes, or relationships into them, have no column or join behind them. Structured queries do not use them.":
    "マッピング済みクラスの属性またはリレーションシップと、マッピング済みクラスへのリレーションシップのうち、{count} 件には対応する列や結合がありません。構造化クエリでは使用されません。",
  "{count} mapped class is deleted; structured queries no longer answer from its tables.":
    "マッピング済みの {count} 件のクラスが削除されます。構造化クエリはそのテーブルから回答しなくなります。",
  "{count} mapped classes are deleted; structured queries no longer answer from their tables.":
    "マッピング済みの {count} 件のクラスが削除されます。構造化クエリはそれらのテーブルから回答しなくなります。",
  "{count} mapped attribute or relationship is deleted; structured queries no longer use its column or join.":
    "マッピング済みの {count} 件の属性またはリレーションシップが削除されます。構造化クエリはその列や結合を使用しなくなります。",
  "{count} mapped attributes or relationships are deleted; structured queries no longer use their columns or joins.":
    "マッピング済みの {count} 件の属性またはリレーションシップが削除されます。構造化クエリはそれらの列や結合を使用しなくなります。",
  "{count} class is mapped from more than one table; structured queries treat it as one table.":
    "{count} 件のクラスは複数のテーブルからマッピングされています。構造化クエリでは 1 つのテーブルとして扱われます。",
  "{count} classes are mapped from more than one table; structured queries treat each of them as one table.":
    "{count} 件のクラスは複数のテーブルからマッピングされています。構造化クエリでは、それぞれ 1 つのテーブルとして扱われます。",
  "{count} class has no table mapping. Structured queries cannot answer it.":
    "{count} 件のクラスはテーブルにマッピングされていません。構造化クエリでは回答できません。",
  "{count} classes have no table mapping. Structured queries cannot answer them.":
    "{count} 件のクラスはテーブルにマッピングされていません。構造化クエリでは回答できません。",
  "{count} mapped term has a label that differs from its table or column name. Structured queries keep using the table or column name.":
    "マッピング済みの {count} 件の用語は、ラベルがテーブル名または列名と異なります。構造化クエリでは引き続きテーブル名または列名が使われます。",
  "{count} mapped terms have a label that differs from their table or column name. Structured queries keep using the table and column names.":
    "マッピング済みの {count} 件の用語は、ラベルがテーブル名または列名と異なります。構造化クエリでは引き続きテーブル名と列名が使われます。",
  "Every class has a table mapping, and so do the attributes and relationships of mapped classes and the relationships into them.":
    "すべてのクラスがテーブルにマッピングされており、マッピング済みクラスの属性とリレーションシップ、およびマッピング済みクラスへのリレーションシップもマッピングされています。",
  "No metric would break.": "壊れるメトリクスはありません。",
  "These governed metrics would break: {metrics}":
    "次のガバナンス対象メトリクスが壊れます: {metrics}",
  "{metric} (needs {class})": "{metric}（{class} が必要）",
  "Run full validation": "完全な検証を実行",
  "The validation failed.": "検証を実行できませんでした。",
  "The validation passed.": "検証に合格しました。",
  "The validation found problems.": "検証で問題が見つかりました。",
  "The checks found these problems in the draft. Explain them and propose fixes:":
    "チェックでドラフトに次の問題が見つかりました。内容を説明し、修正を提案してください:",
  "Checks of revision {revision}": "リビジョン {revision} のチェック",
  Checks: "チェック",
  "{count} error": "エラー {count} 件",
  "{count} errors": "エラー {count} 件",
  "{count} warning": "警告 {count} 件",
  "{count} warnings": "警告 {count} 件",
  "{count} info": "情報 {count} 件",
  "No structural problem found.": "構造上の問題は見つかりませんでした。",
  // The findings and the data checks' errors, by the codes the engine sends.
  "The domain of {property} is {domain}, which is not a class of the draft":
    "{property} のドメイン {domain} はドラフトのクラスではありません",
  "The range of {property} is {range}, which is not a class of the draft":
    "{property} の範囲 {range} はドラフトのクラスではありません",
  "The range of the attribute {property} is {range}, which is not a datatype the Ontology designer accepts":
    "属性 {property} の範囲 {range} は、オントロジーデザイナーで使えるデータ型ではありません",
  "The attribute {property} has the class {range} as its range, not a datatype":
    "属性 {property} の範囲がデータ型ではなくクラス {range} になっています",
  "These classes are subclasses of each other: {classes}":
    "これらのクラスは互いのサブクラスになっています: {classes}",
  "{term} has no label": "{term} にラベルがありません",
  "{count} classes share the label '{label}'":
    "{count} 件のクラスが同じラベル「{label}」を使っています",
  "{count} relationships share the label '{label}'":
    "{count} 件のリレーションシップが同じラベル「{label}」を使っています",
  "{count} attributes share the label '{label}'":
    "{count} 件の属性が同じラベル「{label}」を使っています",
  "{count} terms share the label '{label}'":
    "{count} 件の用語が同じラベル「{label}」を使っています",
  "{term} has no relationship, parent or attribute":
    "{term} にはリレーションシップ、親クラス、属性のいずれもありません",
  "The source catalog could not be read.":
    "ソースカタログを読み取れませんでした。",
  "Breaking metrics could not be checked; the graph database may be unreachable.":
    "壊れるメトリクスを確認できませんでした。グラフデータベースに接続できない可能性があります。",
  "The table mappings of the version the draft was built on could not be read.":
    "ドラフトがベースにしているバージョンのテーブルマッピングを読み取れませんでした。",
  "Only the worst {count} findings are listed.":
    "重大度の高い {count} 件の検出結果のみを表示しています。",
  "Ask the assistant": "アシスタントに質問",
  "Compared with the data": "データとの比較",
  "Full validation": "完全な検証",
  "About full validation": "完全な検証について",
  "Checks logical consistency (HermiT), subclass cycles, disconnected classes and missing labels, among other things. It reports problems but doesn't block Accept. Takes a few seconds. The OoPS! scan runs only when an endpoint is configured, and then sends the draft to that service.":
    "論理的な整合性（HermiT）、サブクラスの循環、つながりのないクラス、ラベルの欠落などをチェックします。問題を報告しますが、承認は妨げません。数秒かかります。OoPS! スキャンはエンドポイントが設定されている場合にのみ実行され、その場合はドラフトをそのサービスに送信します。",
  "SHACL rules: not checked (no rules were given to this run)":
    "SHACL ルール: チェックしていません（この実行には SHACL ルールが渡されていません）",
  "It fails with: {error}": "次のエラーで失敗します: {error}",
  "Help me with this SPARQL query on the draft:":
    "ドラフトに対するこの SPARQL クエリについて手伝ってください:",
  "Help me with this Cypher query on the documents:":
    "ドキュメントに対するこの Cypher クエリについて手伝ってください:",
  "Help me with this SPARQL query on the database:":
    "データベースに対するこの SPARQL クエリについて手伝ってください:",
  "What the query reads": "クエリの対象",
  "Query text": "クエリテキスト",
  Run: "実行",
  "Insert sample": "サンプルを挿入",
  "A query is at most {max} characters.":
    "クエリは {max} 文字以内で入力してください。",
  "Runs on the database with your own grants; the VKG maps the active version, not the draft.":
    "ご自身の権限でデータベース上で実行します。VKG がマッピングするのはドラフトではなく、アクティブなバージョンです。",
  "This proposal is {status}, so its draft can no longer be queried.":
    "この提案の状態は「{status}」のため、ドラフトはクエリできなくなりました。",
  "This proposal is being accepted, so its draft cannot be queried.":
    "この提案は承認中のため、ドラフトはクエリできません。",
  "{ms} ms": "{ms} ミリ秒",
  "revision {revision}": "リビジョン {revision}",
  "only the first rows are shown; add a LIMIT":
    "先頭の行のみ表示しています。LIMIT を追加してください",
  "No rows.": "行がありません。",
  "A question this ontology must be able to answer":
    "このオントロジーが回答できなければならない質問",
  "Expected answer (optional)": "期待される回答（任意）",
  "What a correct answer contains": "正しい回答に含まれるもの",
  "Add question": "質問を追加",
  "The assistant is still working on another message; check again when it is done.":
    "アシスタントはまだ別のメッセージを処理しています。完了してからもう一度チェックしてください。",
  "Not checked": "未チェック",
  "Expected: {expectation}": "期待される回答: {expectation}",
  Check: "チェック",
  "Open query": "クエリを開く",
  Questions: "質問",
  "Ran a {language} query: {count} row":
    "{language} クエリを実行しました: {count} 行",
  "Ran a {language} query: {count} rows":
    "{language} クエリを実行しました: {count} 行",
  "Open in Query console": "クエリコンソールで開く",
  "This draft": "このドラフト",
  "Classes, attributes and relationships, no data rows.":
    "クラス、属性、リレーションシップ。データ行はありません。",
  "Entities and facts extracted from the documents.":
    "ドキュメントから抽出したエンティティとファクト。",
  "Live rows through the active version, not this draft.":
    "このドラフトではなく、アクティブなバージョンを通したライブの行。",
  "Live rows through active v{version}, not this draft.":
    "このドラフトではなく、アクティブな v{version} を通したライブの行。",
  "Not sure how to write the query? Insert a sample.":
    "クエリの書き方がわからない場合は、サンプルを挿入してください。",
  "Not sure how to write the query? Insert a sample or ask the assistant.":
    "クエリの書き方がわからない場合は、サンプルを挿入するか、アシスタントに質問してください。",
  "Info about query targets": "クエリの対象についての情報",
  "Not checked on this draft (last result on another draft: {result})":
    "このドラフトでは未チェック（別のドラフトでの最後の結果: {result}）",
  "Run on database": "データベースで実行",
  'Run query of question "{question}" on the database':
    "質問「{question}」のクエリをデータベースで実行",
  "View suggested change": "提案された変更を表示",
  'View the change suggested for question "{question}"':
    "質問「{question}」に提案された変更を表示",
  "Can answer": "回答可能",
  "Can express, no data": "表現可能（データなし）",
  "Can't express yet": "まだ表現できない",
  "Loading the conversation": "会話を読み込み中",
  "A message, with the terms sent with it, is at most 8 KB; Japanese, Korean and other non-Latin characters take up to 3 bytes each.":
    "メッセージは、一緒に送る用語を含めて最大 8 KB です。日本語、韓国語などのラテン文字以外の文字は 1 文字あたり最大 3 バイトになります。",
  "The validation's status could not be read":
    "検証の状態を読み取れませんでした",
  "Validation of revision {revision}, out of date: run it again.":
    "リビジョン {revision} の検証結果は古くなっています。もう一度実行してください。",
  "A query is at most 8 KB; Japanese, Korean and other non-Latin characters take up to 3 bytes each.":
    "クエリは最大 8 KB です。日本語、韓国語などのラテン文字以外の文字は 1 文字あたり最大 3 バイトになります。",
  'Check question "{question}"': "質問「{question}」をチェック",
  'Open query of question "{question}"': "質問「{question}」のクエリを開く",
  'More actions for question "{question}"': "質問「{question}」のその他の操作",
  "Show reasoning": "理由を表示",
  'Show reasoning for question "{question}"': "質問「{question}」の理由を表示",
  "Delete question?": "質問を削除しますか？",
  "It is removed, with its last check, for every draft of this namespace and cannot be undone.":
    "この質問は最後のチェック結果とともに、この名前空間のすべてのドラフトから削除されます。この操作は元に戻せません。",
  "It is removed for every draft of this namespace and cannot be undone.":
    "この質問は、この名前空間のすべてのドラフトから削除されます。この操作は元に戻せません。",
  "The request was blocked before it reached the server, most likely because it is larger than 8 KB (Japanese, Korean and other non-Latin characters take up to 3 bytes each). Shorten the text and try again.":
    "リクエストはサーバーに届く前にブロックされました。8 KB を超えていることが主な原因と考えられます（日本語、韓国語などのラテン文字以外の文字は 1 文字あたり最大 3 バイトになります）。テキストを短くしてもう一度お試しください。",
  "This change is too large to send: a change is at most 8 KB, and Japanese, Korean and other non-Latin characters take up to 3 bytes each. Shorten the text.":
    "この変更は大きすぎるため送信できません。変更は最大 8 KB で、日本語、韓国語などのラテン文字以外の文字は 1 文字あたり最大 3 バイトになります。テキストを短くしてください。",
  "Pick a target class first.": "先に対象クラスを選択してください。",
  "Retired: its ontology was deleted": "廃止（オントロジーは削除済み）",
  "Requested by {user}": "要求者: {user}",

  // COA metrics and graph sources.
  "The {noun} {engine} compiled and ran.":
    "{engine} がコンパイルして実行した {noun}。",
  query: "クエリ",
  // RDF_SPARQL graph sources (NL→SPARQL strategy).
  "Blocked — {reason}": "ブロックされました — {reason}",
  "Graph query failed — {reason}": "グラフクエリに失敗しました — {reason}",
  "Graph ontology context loaded.":
    "グラフのオントロジーコンテキストを読み込みました。",
  "SPARQL firewall passed.": "SPARQL ファイアウォールを通過しました。",
  "Graph query executed.": "グラフクエリを実行しました。",
  "Passed; capped at {limit} rows.": "通過しました。上限は {limit} 行です。",
  "Returned {rows} row(s) from source {source}.":
    "ソース {source} から {rows} 行を返しました。",
  "Returned {rows} row(s).": "{rows} 行を返しました。",
  "NL→SPARQL strategy abandoned.": "NL→SPARQL 戦略を中止しました。",
  "Demo stub: each sample prompt sends a structured request (metric, segments, grouping) to the COA metric engine.":
    "デモ用スタブ: 各サンプルプロンプトは、構造化リクエスト（メトリクス、セグメント、グループ化）を COA メトリクスエンジンに送信します。",
  "Evaluating with COA EvaluateMetrics": "COA EvaluateMetrics で評価中",
  "Matching graph segments": "グラフのセグメントを照合中",
  "Loading graph ontology context":
    "グラフのオントロジーコンテキストを読み込み中",
  "Checking query safety": "クエリの安全性を確認中",
  "Querying the graph": "グラフに問い合わせ中",
  "COA EvaluateMetrics": "COA EvaluateMetrics",
  "Match graph segments": "グラフのセグメントを照合",
  "Assemble graph ontology context": "グラフのオントロジーコンテキストを構築",
  "SPARQL Firewall": "SPARQL ファイアウォール",
  "Execute SPARQL on graph": "グラフで SPARQL を実行",
  "NL→SPARQL strategy failed": "NL→SPARQL 戦略に失敗",
  "Graph database (SPARQL)": "グラフデータベース（SPARQL）",
  decimal: "decimal",
  "Graph metric {name} created.": "グラフメトリクス「{name}」を作成しました。",
  "Fragment metric": "フラグメントメトリクス",
  "No metrics have been defined yet. Create a metric, or import an OSI, Ossie 0.2 or COA-native file.":
    "メトリクスはまだ定義されていません。メトリクスを作成するか、OSI、Ossie 0.2、または COA-native ファイルをインポートしてください。",
  "Graph (SPARQL)": "グラフ（SPARQL）",
  "COA EvaluateMetrics answered {status} ({count} executions){as}.":
    "COA EvaluateMetrics の応答: {status}（実行 {count} 回{as}）。",

  // Console text for graph sources, interchange and the Evaluate page.
  "Neptune accepts only port {port}; registration refuses any other port.":
    "Neptune で使用できるポートは {port} のみです。それ以外のポートは登録時に拒否されます。",
  "Must be {port}, the only port a Neptune source accepts.":
    "{port} を指定してください。Neptune ソースで使用できるポートはこれだけです。",
  "The endpoint's port must be {port}, the only port a Neptune source accepts.":
    "エンドポイントのポートは {port} にしてください。Neptune ソースで使用できるポートはこれだけです。",
  "Predicate policy": "述語の制約",
  "Predicate policy must be a JSON object of predicate declarations.":
    "述語の制約は、述語の宣言を含む JSON オブジェクトで入力してください。",
  "JSON declarations about predicates: functional, inverseFunctional and iriValued are booleans; datatypes is a list of datatype IRIs. Declare only constraints your source guarantees. Splits, filters and measures need these declarations; members and counts do not.":
    "述語の制約を JSON で宣言します。functional、inverseFunctional、iriValued は真偽値、datatypes はデータ型 IRI のリストです。データソースが保証する制約だけを宣言してください。内訳、フィルター、指標にはこの宣言が必要ですが、メンバー一覧と件数には不要です。",
  "{file} ({kind})": "{file}（{kind}）",
  "Exported {count} file: {files}.":
    "{count} 件のファイルをエクスポートしました: {files}。",
  "Exported {count} files: {files}.":
    "{count} 件のファイルをエクスポートしました: {files}。",
  "{exported} Not in either file: {named}.{legacy}":
    "{exported}どちらのファイルにも含まれていないもの: {named}。{legacy}",
  "Export failed: {error}": "エクスポートに失敗しました: {error}",
  "Imported {count} objects from an Ossie 0.2 file.":
    "Ossie 0.2 ファイルから {count} 件のオブジェクトをインポートしました。",
  "Imported {count} objects from a COA-native file.":
    "COA-native ファイルから {count} 件のオブジェクトをインポートしました。",
  "Import failed: {error}": "インポートに失敗しました: {error}",
  "Choose files": "ファイルを選択",
  "Choose file": "ファイルを選択",
  "Drop files to upload": "アップロードするファイルをドロップ",
  "Drop file to upload": "アップロードするファイルをドロップ",
  "Remove file {index}": "ファイル {index} を削除",
  "Show fewer files": "表示を減らす",
  "Show more files": "さらにファイルを表示",
  "SQL definitions": "SQL の定義",
  "graph definitions": "グラフの定義",
  "Graph metrics": "グラフメトリクス",
  // Deleting a graph metric, and the Governed metrics table.
  "Delete graph metric": "グラフメトリクスを削除",
  "Permanently delete graph metric {name}?":
    "グラフメトリクス {name} を完全に削除しますか？",
  "It is removed from this workspace. This cannot be undone.":
    "このワークスペースから削除されます。この操作は元に戻せません。",
  "“{name}” was not found; it may already have been deleted.":
    "「{name}」が見つかりません。すでに削除されている可能性があります。",
  "Cannot delete “{name}”: {message}": "「{name}」を削除できません: {message}",
  "Delete failed: {message}": "削除に失敗しました: {message}",
  "The service is busy; try again in a moment.":
    "サービスが混み合っています。しばらくしてからもう一度お試しください。",
  "Graph metric “{name}” deleted.":
    "グラフメトリクス「{name}」を削除しました。",
  "Governed metrics": "ガバナンス対象メトリクス",
  "Aggregate metrics": "集計メトリクス",
  Dataset: "データセット",
  "Graph metric selection": "グラフメトリクスの選択",
  "Aggregate metric selection": "集計メトリクスの選択",
  Entity: "エンティティ",
  Parameters: "パラメーター",
  "Evaluate metrics": "メトリクスを評価",
  "Single condition": "単一条件",
  AND: "AND",
  OR: "OR",
  "NOT (exclusion)": "NOT（除外）",
  "Threshold change": "しきい値の変更",
  "Group by DMA": "DMA 別にグループ化",
  "Typed refusal": "コード付きの拒否",
  "The members this parameterized metric selects, and the inputs it takes.":
    "このパラメーター化されたメトリクスが選択するメンバーと、受け取る入力です。",
  "Member definition (fragment)": "メンバー定義（フラグメント）",
  "Member key": "メンバーキー",
  Subject: "サブジェクト",
  Joins: "結合",
  Alias: "エイリアス",
  On: "結合条件",
  "No joins": "結合なし",
  Filters: "フィルター",
  Operator: "演算子",
  "No filters": "フィルターなし",
  Default: "既定値",
  Bounds: "範囲",
  "Allowed values": "許可される値",
  "No parameters": "パラメーターなし",
  Dimensions: "ディメンション",
  "{column} via {table} {alias}": "{table} {alias} 経由の {column}",
  "No dimensions": "ディメンションなし",
  "Answered in the Playground": "プレイグラウンドで回答",
  "Ask for this SQL metric by name in the Playground. Evaluate metrics runs graph metrics and aggregate metrics. A metric you just created can take up to 5 minutes to be found.":
    "プレイグラウンドでこの SQL メトリクスを名前で質問してください。メトリクスの評価はグラフメトリクスと集計メトリクスを実行します。作成したばかりのメトリクスは、見つかるまで最大 5 分かかることがあります。",
  "Ask for this SQL metric by name in the Playground. A metric you just created can take up to 5 minutes to be found.":
    "プレイグラウンドでこの SQL メトリクスを名前で質問してください。作成したばかりのメトリクスは、見つかるまで最大 5 分かかることがあります。",
  "Open the Playground": "プレイグラウンドを開く",
  "Entity class IRI": "エンティティクラス IRI",
  "Parameter name": "パラメーター名",
  Minimum: "最小値",
  Maximum: "最大値",
  "Description is longer than {max} characters":
    "説明が {max} 文字を超えています",
  "Graph (SPARQL) definition": "グラフ（SPARQL）定義",
  "New entity name": "新しいエンティティの名前",
  "A name for the kind of member, for example housemate.":
    "メンバーの種類を表す名前です（例: housemate）。",
  "Name the entity": "エンティティに名前を付ける",
  "Member class IRI": "メンバークラス IRI",
  "The rdf:type of the entity's members in the graph, for example https://example.test/affinity/schema/Housemate.":
    "グラフ内でのエンティティのメンバーの rdf:type です（例: https://example.test/affinity/schema/Housemate）。",
  "Paste the class IRI": "クラス IRI を貼り付け",
  "Member variable": "メンバー変数",
  "The SPARQL variable that binds each member.":
    "各メンバーを束縛する SPARQL 変数です。",
  "SPARQL body": "SPARQL 本体",
  "Add parameter": "パラメーターを追加",
  "Create graph metric": "グラフメトリクスを作成",
  Number: "数値",
  Enum: "列挙型",
  "Entity (IRI)": "エンティティ（IRI）",
  "{minimum} to {maximum}": "{minimum}〜{maximum}",
  "at least {minimum}": "{minimum} 以上",
  "at most {maximum}": "{maximum} 以下",
  "one of {values}": "{values} のいずれか",
  "default {value}": "既定値 {value}",
  "compared with {operator}": "{operator} で比較",
  "A member with no row or edge for the condition is not in the segment.":
    "条件に該当する行またはエッジがないメンバーは、セグメントに含まれません。",
  "No description": "説明なし",
  Absence: "不在",
  "Not declared": "宣言なし",
  Presets: "プリセット",
  'Data type of the value the metric returns, for example "integer" or "decimal".':
    'メトリクスが返す値のデータ型です（例: "integer"、"decimal"）。',
  "This metric is defined by a fragment (member body, parameters, dimensions). Its fragment is kept unchanged when you save here; edit the fragment itself through the metrics API.":
    "このメトリクスはフラグメント（メンバー本体、パラメーター、ディメンション）で定義されています。ここで保存してもフラグメントは変更されません。フラグメント自体はメトリクス API で編集してください。",
  "No value": "値なし",
  "{avg} (sum {sum} over {count})": "{avg}（合計 {sum}、件数 {count}）",
  "{count} execution": "実行 {count} 回",
  "{count} executions": "実行 {count} 回",
  "{count} member": "{count} 件のメンバー",
  "{count} members": "{count} 件のメンバー",
  " member": " 件のメンバー",
  " members": " 件のメンバー",
  "Refused ({code})": "拒否（{code}）",
  Required: "必須",
  "Between {minimum} and {maximum}": "{minimum}〜{maximum}",
  "Outside the declared bounds; the API will refuse it.":
    "宣言された範囲外です。API はこの値を拒否します。",
  "The {entity} IRI": "{entity} の IRI",
  "Before this change: {previous}": "変更前: {previous}",
  "Refused: {code}": "拒否: {code}",
  Code: "コード",
  "API: {message}": "API: {message}",
  "Some members fall in more than one group, so the group values need not add up to the total.":
    "一部のメンバーは複数のグループに属するため、グループごとの値の合計が全体と一致しない場合があります。",
  "Grain: {grain}": "粒度: {grain}",
  "{start} to {end}": "{start}〜{end}",
  "Compiled query ({language})": "コンパイル済みクエリ（{language}）",
  "Compiled query": "コンパイル済みクエリ",
  "This API did not return the compiled query.":
    "この API はコンパイル済みクエリを返しませんでした。",
  "Leave out the members this condition selects":
    "この条件で選択されるメンバーを除外します",
  "Exclude (NOT)": "除外（NOT）",
  Preset: "プリセット",
  "A named set of parameter values": "名前付きのパラメーター値の組み合わせ",
  "member_count (built-in)": "member_count（組み込み）",
  "members (list or count)": "members（一覧または件数）",
  " (too many to list)": "（一覧に表示するには多すぎます）",
  " (member list unavailable)": "（メンバー一覧は利用できません）",
  "Failed to load the namespace catalog: {error}":
    "名前空間のカタログを読み込めませんでした: {error}",
  "Choose a segment": "セグメントを選択",
  "Choose a segment or metric that identifies one member entity.":
    "メンバーのエンティティを一意に特定できるセグメントまたはメトリクスを選択してください。",
  "Evaluate a graph metric over a segment's members. SQL metrics are answered in the {playground}.":
    "セグメントのメンバーに対してグラフメトリクスを評価します。SQL メトリクスは{playground}で回答されます。",
  Segment: "セグメント",
  "Choose a metric": "メトリクスを選択",
  "Condition {number}": "条件 {number}",
  "Add condition": "条件を追加",
  "Copy last condition": "最後の条件をコピー",
  "Combine the conditions": "条件の組み合わせ方",
  "All conditions (AND)": "すべての条件（AND）",
  "Any condition (OR)": "いずれかの条件（OR）",
  "{count} conditions; the API takes at most {max}, so it will refuse this call.":
    "条件が {count} 件あります。API が受け付けるのは最大 {max} 件のため、この呼び出しは拒否されます。",
  "Group by (optional)": "グループ化（任意）",
  Grain: "粒度",
  "Default ({grain})": "既定（{grain}）",
  "From (optional)": "開始（任意）",
  Inclusive: "この日を含む",
  "To (optional)": "終了（任意）",
  Exclusive: "この日を含まない",
  "The call was refused before it could be answered.":
    "回答される前に呼び出しが拒否されました。",
  "A parameter value is outside its declared bounds.":
    "パラメーターの値が宣言された範囲外です。",
  "A parameter value is not one of its allowed values.":
    "パラメーターの値が、許可された値のいずれでもありません。",
  "A value does not fit the type its field or parameter declares.":
    "値が、フィールドまたはパラメーターで宣言された型に合いません。",
  "A parameter without a default was left empty.":
    "既定値のないパラメーターが空のままです。",
  "The segment declares no such preset.":
    "セグメントにそのプリセットは宣言されていません。",
  "The metric does not allow grouping by that field.":
    "このメトリクスでは、そのフィールドによるグループ化は許可されていません。",
  "The metric does not allow filtering on that field.":
    "このメトリクスでは、そのフィールドによるフィルターは許可されていません。",
  "That grain is not served for this field.":
    "このフィールドでは、その粒度は提供されていません。",
  "The metric cannot be read over a time range.":
    "このメトリクスは期間を指定して読み取れません。",
  "The time range is not a valid [start, end).":
    "期間が有効な [start, end) ではありません。",
  "The read would count some facts more than once, so it is refused.":
    "この読み取りでは一部のファクトが重複して集計されるため、拒否されます。",
  "The source's query language or dialect is not served.":
    "データソースのクエリ言語または方言には対応していません。",
  "This entity's graph source cannot answer here yet; the reason and the fix are below.":
    "このエンティティのグラフデータソースは、ここではまだ回答できません。理由と対処方法を以下に示します。",
  "The namespace declares no such metric.":
    "名前空間にそのメトリクスは宣言されていません。",
  "A call takes at most {max} segment conditions.":
    "1 回の呼び出しで指定できるセグメント条件は最大 {max} 件です。",
  "The API does not serve a feature this call uses.":
    "この呼び出しで使用している機能は API で提供されていません。",
  "The request carries a field this API does not accept.":
    "リクエストに、この API が受け付けないフィールドが含まれています。",
  "The conditions select different kinds of members.":
    "条件ごとに異なる種類のメンバーが選択されています。",
  "The call exceeds a configured resource limit.":
    "呼び出しが設定済みのリソース上限を超えています。",
  "More than one declared relationship joins the datasets this read needs, so it can't choose one.":
    "この読み取りに必要なデータセットを結ぶ宣言済みの関係が複数あるため、1 つを選べません。",
  "A parameter is bound twice with different values, for example by a preset and by a value.":
    "パラメーターが異なる値で 2 回バインドされています（例: プリセットと値の両方）。",
  "The request gives the same import or export option different values. Use one value for each option.":
    "同じインポートまたはエクスポートのオプションに異なる値が指定されています。各オプションには 1 つの値を指定してください。",
  "This document export can use only one data source. This namespace uses more than one; choose another document format.":
    "このドキュメントのエクスポートで使用できるデータソースは 1 つだけです。この名前空間では複数が使用されています。別のドキュメント形式を選択してください。",
  "The read spans datasets on different sources, which one call can't join.":
    "この読み取りは異なるソースのデータセットにまたがっており、1 回の呼び出しでは結合できません。",
  "The call ran out of time before its query was sent; try again.":
    "クエリを送信する前に呼び出しの制限時間が切れました。もう一度お試しください。",
  "The compiled query is not a shape the service runs, so it was not sent.":
    "コンパイルされたクエリはサービスが実行する形ではないため、送信されませんでした。",
  "A graph body reaches outside the source's graph.":
    "グラフ本体がソースのグラフの外側を参照しています。",
  "The query guard refused the compiled query; it was not sent.":
    "クエリガードがコンパイルされたクエリを拒否したため、送信されませんでした。",
  "The measured field's type can't be added exactly, for example a double.":
    "集計するフィールドの型は正確に加算できません（例: double）。",
  "The service refused the call for an internal reason it does not show.":
    "サービスは、表示しない内部的な理由でこの呼び出しを拒否しました。",
  "A value that must be a full IRI is not one.":
    "完全な IRI である必要がある値が IRI ではありません。",
  "The compiled query does not parse.":
    "コンパイルされたクエリを解析できません。",
  "A part of the request has the wrong shape.":
    "リクエストの一部の形が正しくありません。",
  "The read needs a declaration the metric doesn't have, such as a time dimension.":
    "この読み取りには、メトリクスにない宣言（時間ディメンションなど）が必要です。",
  "The service can't answer this yet: the outcome waits on a pending decision.":
    "サービスはまだこれに回答できません。結果は保留中の決定を待っています。",
  "A graph body uses a predicate the source does not allow.":
    "グラフ本体が、ソースで許可されていない述語を使っています。",
  "An object the call names has changed since it was read; reload and try again.":
    "呼び出しで指定したオブジェクトは読み込み後に変更されています。再読み込みしてもう一度お試しください。",
  "The time range names a calendar the source does not declare.":
    "期間で、ソースが宣言していないカレンダーを指定しています。",
  "That field can't be reached through the metric's declared relationships.":
    "そのフィールドには、メトリクスの宣言済みの関係を通じて到達できません。",
  "The source does not support something this call needs, such as a filtered metric beside other metrics or segment groups joined by OR.":
    "ソースは、この呼び出しに必要な機能（他のメトリクスと並べたフィルター付きメトリクスや、OR で結んだセグメントグループなど）をサポートしていません。",
  "The compiled query uses a form the query guard does not allow.":
    "コンパイルされたクエリは、クエリガードが許可しない形を使っています。",
  "The service does not serve this kind of read yet.":
    "サービスはこの種類の読み取りにまだ対応していません。",
  "The call names an object of the wrong kind in one of its places.":
    "呼び出しのいずれかの位置で、種類の異なるオブジェクトを指定しています。",
  "The query failed in the engine; nothing was retried.":
    "クエリはエンジンで失敗しました。再試行は行われていません。",
  "The metric service may not read this metric's source, so the query did not run. Ask your administrator to give it access.":
    "メトリクスサービスにはこのメトリクスのデータソースを読み取る権限がないため、クエリは実行されませんでした。管理者にアクセス権の付与を依頼してください。",
  "The result counted some facts more than once, so the answer is refused.":
    "結果で一部のファクトが複数回数えられたため、回答は拒否されました。",
  "Some members have no value for the grouping field, so the groups would not add up.":
    "グループ化するフィールドの値がないメンバーがいるため、グループの合計が一致しません。",
  "A measured value is not a number of the field's type.":
    "集計する値が、フィールドの型の数値ではありません。",
  "The engine returned a member that is not valid for the entity.":
    "エンジンが、エンティティとして有効でないメンバーを返しました。",
  "The engine's result could not be read.":
    "エンジンの結果を読み取れませんでした。",
  "The answer has more rows or groups than the call's limit; nothing partial is shown.":
    "回答の行数またはグループ数が呼び出しの上限を超えています。部分的な結果は表示されません。",
  "The engine did not answer in time; try again, or narrow the call.":
    "エンジンが時間内に応答しませんでした。もう一度試すか、呼び出しの範囲を狭めてください。",
  "Two definitions in this namespace claim the same alias.":
    "この名前空間の 2 つの定義が同じエイリアスを使っています。",
  "A stored object waits for a backfill and cannot be answered yet.":
    "保存済みのオブジェクトがバックフィル待ちのため、まだ回答できません。",
  "An entity is declared again with a different identity.":
    "エンティティが異なる ID で再度宣言されています。",
  "A stored record cannot be read; it is reported, not skipped.":
    "保存済みのレコードを読み取れません。読み飛ばさずに報告しています。",
  "A graph body's patterns do not all connect to the member variable.":
    "グラフ本体のパターンが、すべてメンバー変数につながっていません。",
  "A document repeats a key.": "ドキュメントでキーが重複しています。",
  "Two metric definitions in one import share a name.":
    "1 回のインポートで 2 つのメトリクス定義が同じ名前を使っています。",
  "A phrase used in questions would have two meanings: two metrics or segments answer to it. Give each phrase to one definition.":
    "質問で使われる語句に 2 つの意味ができてしまいます。2 つのメトリクスまたはセグメントがその語句に対応しています。語句は 1 つの定義だけに割り当ててください。",
  "This metric repeats the measure and filters of a stored metric that answers to the same phrase.":
    "このメトリクスは、同じ語句に対応する保存済みメトリクスの測定値とフィルターを繰り返しています。",
  "A definition with that name already exists in this namespace.":
    "この名前空間には、その名前の定義がすでに存在します。",
  "The metric-record file names a metric that already exists in this namespace, including one created during import. Nothing in the file was imported.":
    "メトリクスレコードファイルに、この名前空間ですでに存在するメトリクスの名前が含まれています。インポート中に別の書き込み処理で作成されたものも含みます。ファイル内のデータは何もインポートされていません。",
  "The metric-record file contains more than 200 records, the limit for one import. Nothing in the file was imported.":
    "メトリクスレコードファイルのレコード数が、1 回のインポートの上限である 200 件を超えています。ファイル内のデータは何もインポートされていません。",
  "The metric-record file could not be read under the strict JSON or YAML rules. Anchors, aliases, duplicate keys, explicit tags and non-finite numbers are not allowed. Nothing in the file was imported.":
    "メトリクスレコードファイルを、厳密な JSON または YAML の規則に従って読み取れませんでした。アンカー、エイリアス、重複キー、明示的なタグ、非有限数は使用できません。ファイル内のデータは何もインポートされていません。",
  "This namespace has no relational dataset for an Ossie export; use the COA-native export.":
    "この名前空間には Ossie エクスポートに使えるリレーショナルデータセットがありません。COA-native エクスポートを使ってください。",
  "Another definition refers to this one, so it cannot be removed.":
    "他の定義がこれを参照しているため、削除できません。",
  "Saving this would turn a fragment metric into a raw SQL metric. Send its fragment to keep it, or opt in to the conversion.":
    "保存するとフラグメントメトリクスが raw SQL メトリクスに変わります。維持するにはフラグメントを送信し、変換する場合は明示的に指定してください。",
  "A definition's metadata contradicts itself, for example a grain that is not among its grains.":
    "定義のメタデータが矛盾しています（例: 粒度の一覧にない粒度）。",
  "A definition is bound to a source of the wrong kind.":
    "定義が種類の異なるソースにバインドされています。",
  "The dataset or its data source does not exist here or does not fit, for example a data source that is not registered in this namespace.":
    "データセットまたはそのデータソースが存在しないか、合っていません（例: この名前空間に登録されていないデータソース）。",
  "A configured catalog or policy file cannot be read.":
    "設定済みのカタログファイルまたはポリシーファイルを読み取れません。",
  "A JSON document does not parse.": "JSON ドキュメントを解析できません。",
  "A YAML document does not parse.": "YAML ドキュメントを解析できません。",
  "A registration check found data that contradicts a declaration.":
    "登録チェックで、宣言と矛盾するデータが見つかりました。",
  "The object changed since it was read; reload it and try again.":
    "読み込み後にオブジェクトが変更されています。再読み込みしてもう一度お試しください。",
  "A definition or document does not fit the schema.":
    "定義またはドキュメントがスキーマに適合していません。",
  "Two metric definitions share this name; the definition used by Evaluate is the one answered.":
    "2 つのメトリクス定義が同じ名前です。回答にはメトリクスの評価で使用する定義が使われます。",
  "The catalog changed after it was read; try again.":
    "読み込み後にカタログが変更されました。もう一度お試しください。",
  "A registration no longer matches the declarations it was made for.":
    "登録が、作成時の宣言と一致しなくなっています。",
  "A graph body uses a variable no pattern binds.":
    "グラフ本体が、どのパターンもバインドしていない変数を使っています。",
  "A definition refers to an object that does not exist.":
    "定義が存在しないオブジェクトを参照しています。",
  "A body uses syntax outside the admitted grammar.":
    "本体が、許可されている文法の外の構文を使っています。",
  "A YAML document uses anchors, aliases or tags, which a definition may not.":
    "YAML ドキュメントが、定義では使えないアンカー、エイリアス、またはタグを使っています。",
  "Exclusion (NOT) needs All conditions (AND) and at least one included condition; the API will refuse this call.":
    "除外（NOT）には「すべての条件（AND）」と、除外しない条件が 1 つ以上必要です。API はこの呼び出しを拒否します。",
  "Groups overlap: {answer}": "グループの重複: {answer}",
  yes: "あり",
  no: "なし",
  "Range: {start} to {end}": "期間: {start}〜{end}",
  "Re-verify": "再検証",
  "Verification history": "検証履歴",
  "Reachability check failed": "到達性チェックに失敗しました",
  "The endpoint could not be reached. Use Re-verify to try again.":
    "エンドポイントに到達できませんでした。再検証を使ってもう一度お試しください。",
  "Endpoint verified": "エンドポイントを検証しました",
  'The graph endpoint is reachable. Questions are answered from it once an imported ontology names this source on its classes with coa_import:dataSourceName "{name}".':
    'グラフのエンドポイントに到達できます。インポート済みのオントロジーがクラスに coa_import:dataSourceName "{name}" でこのソースを指定すると、質問にはこのエンドポイントから回答します。',
  "No saved metric matched this question; this answer comes from a generated query.":
    "この質問に一致する保存済みメトリクスはありません。この回答は生成されたクエリによるものです。",
  "No saved metric matched this question; this answer comes from related documents.":
    "この質問に一致する保存済みメトリクスはありません。この回答は関連する文書によるものです。",
  "Confidence {percent}%": "信頼度 {percent}%",
  "Why?": "根拠を見る",
  // A bracketed group in the trace.
  "({segments})": "（{segments}）",
  // One Import and one Export.
  " Metrics of the legacy metric store export as OSI 1.0: choose Export, then the OSI 1.0 format.":
    "レガシーメトリクスストアのメトリクスは OSI 1.0 でエクスポートします。「エクスポート」を選び、形式に OSI 1.0 を選択してください。",
  "Accepted format: .json, .yaml, .yml (OSI 1.0, Ossie 0.2 or COA-native)":
    "対応形式: .json、.yaml、.yml（OSI 1.0、Ossie 0.2、COA-native）",
  "An OSI 1.0, Ossie 0.2 or COA-native file. The format is read from the file.":
    "OSI 1.0、Ossie 0.2、COA-native のいずれかのファイル。形式はファイルから判定します。",
  "COA-native (graph definitions)": "COA-native（グラフの定義）",
  "Export metrics": "メトリクスをエクスポート",
  "Format: {format}": "形式: {format}",
  "Import metrics": "メトリクスをインポート",
  "Metrics file": "メトリクスファイル",
  "None (the file names its own sources)":
    "なし（ファイルに記載のデータソースを使用）",
  "OSI 1.0 (YAML)": "OSI 1.0（YAML）",
  "OSI 1.0": "OSI 1.0",
  "Ossie 0.2 (SQL definitions)": "Ossie 0.2（SQL の定義）",
  "The Ossie field {field} does not read a single source column, so it cannot fill the form.":
    "Ossie フィールド {field} は単一のソース列を読み取らないため、フォームに入力できません。",
  "All metric definitions (JSON)": "すべてのメトリクス定義（JSON）",
  "Target data source (optional)": "配置先のデータソース（任意）",
  "The data source in this workspace that the datasets of a file from another tool are placed in. A file exported from COA names its own sources.":
    "他のツールのファイルに含まれるデータセットを配置する、このワークスペースのデータソースです。COA からエクスポートしたファイルには、それぞれのデータソースが記載されています。",
  "The file is neither an OSI 1.0, an Ossie 0.2 nor a COA-native document.":
    "このファイルは OSI 1.0、Ossie 0.2、COA-native のいずれの形式でもありません。",
  "Metric files for upload must be 3 MiB or smaller.":
    "アップロードするメトリクスファイルは 3 MiB 以下にしてください。",
  "The file could not be read. Choose it again.":
    "ファイルを読み取れませんでした。もう一度選択してください。",
  "The metrics you choose below.": "以下で選択したメトリクスです。",
  "SQL metrics are exported in Ossie 0.2 format and graph metrics in COA-native format. You get one file for each kind this namespace holds.":
    "SQL メトリクスは Ossie 0.2 形式、グラフメトリクスは COA-native 形式でエクスポートされます。この名前空間にある種類ごとに 1 つのファイルを取得します。",
  // The Import dialog's loss preview.
  "Import the rest": "残りをインポート",
  "{imported} 1 item was not stored: {items}.":
    "{imported}1 件の項目は保存されませんでした: {items}。",
  "{imported} {count} items were not stored: {items}.":
    "{imported}{count} 件の項目は保存されませんでした: {items}。",
  " Imported with warnings: {items}.":
    "警告付きでインポートしました: {items}。",
  // List and sentence punctuation around translated text.
  ", ": "、",
  ".": "。",
  "1 item in this file cannot be stored":
    "このファイルの 1 件の項目は保存できません",
  "{count} items in this file cannot be stored":
    "このファイルの {count} 件の項目は保存できません",
  "Nothing has been imported. Import the rest to store everything else, or cancel to import nothing.":
    "まだ何もインポートされていません。「残りをインポート」を選ぶとそれ以外をすべて保存します。キャンセルすると何もインポートしません。",
  "The SPARQL endpoint is reachable and authorized.":
    "SPARQL エンドポイントに到達でき、アクセスが許可されています。",
  "Checking endpoint": "エンドポイントを確認中",
  "Verifying that the SPARQL endpoint is reachable.":
    "SPARQL エンドポイントに到達できるか確認しています。",
  "no imported ontology links a class to this namespace's graph source":
    "この名前空間のグラフデータソースにクラスを関連付けている、インポート済みのオントロジーがありません",
  "no verified graph source could be resolved for the matched classes":
    "一致したクラスに対応する、検証済みのグラフデータソースが見つかりませんでした",
  "the graph source's engine is not supported":
    "このグラフデータソースのエンジンはサポートされていません",
  "the generated SPARQL was rejected as unsafe":
    "生成された SPARQL は安全でないため拒否されました",
  "federated (SERVICE) queries are not allowed":
    "フェデレーテッドクエリ (SERVICE) は使えません",
  "the query could not carry the graph store's time limit":
    "クエリにグラフストアの時間制限を付けられませんでした",
  "the query reads a property your access does not include":
    "クエリが、アクセス権に含まれないプロパティを読み取ります",
  "not ": "NOT ",
  "a segment": "セグメント",
  " or ": " または ",
  " and ": " かつ ",
  "listing members": "メンバーを一覧表示",
  "counting members": "メンバー数を集計",
  ", grouped by {fields}": "{fields} 別に",
  " on {entity}": "（{entity}）",
  "Matched {segments}{entity}, {read}{grouped}.":
    "{segments}{entity} に一致し、{grouped}{read}しました。",
  " as {principal}": "、プリンシパル {principal}",
  "COA EvaluateMetrics answered {status} ({count} execution){as}.":
    "COA EvaluateMetrics の応答: {status}（実行 {count} 回{as}）。",
  "the graph endpoint returned an error":
    "グラフのエンドポイントがエラーを返しました",
  "the query names a term the data stores only under its sub-terms, and the rewrite did not fix it":
    "クエリが、データではサブ用語の下にのみ格納されている用語を指定しており、書き換えでも解決しませんでした",
  "a name in the query is stored differently in the data":
    "クエリ内の名前が、データでは別の形で格納されています",
  "{term} (its data is under {children})":
    "{term}（データは {children} の下にあります）",
  "No data is stored under {pairs}. The store does not infer, so the query was rewritten to name the stored terms.":
    "{pairs} の下にはデータが格納されていません。ストアは推論を行わないため、格納されている用語を指定するようにクエリを書き換えました。",
  '"{name}" was a pattern of spellings; asked for the name itself':
    "「{name}」は綴りのパターンだったため、名前そのものを問い合わせました",
  '"{name}" is not stored; the closest stored names are {stored}':
    "「{name}」は格納されていません。最も近い格納済みの名前は {stored} です",
  '"{name}" is not stored': "「{name}」は格納されていません",
  '"{name}" is stored as {stored}':
    "「{name}」は {stored} として格納されています",
  '"{name}" is not stored as written':
    "「{name}」は記述どおりには格納されていません",
  "Names checked against the data: {parts}. The query was rewritten once.":
    "データと照合した名前: {parts}。クエリを 1 回書き換えました。",
  "Matching the governed catalog": "ガバナンス対象カタログと照合中",
  "Governed call": "ガバナンス対象の呼び出し",
  "Governed catalog": "ガバナンス対象カタログ",
  "Choose subject": "対象を選択",
  "(default graph)": "（デフォルトグラフ）",
  "(deployment region)": "（デプロイ先のリージョン）",
  "- optional": "（任意）",
  "Answered from": "回答元",
  "Graph endpoint": "グラフエンドポイント",
  "Last verified": "最終検証",
  "Must be a port number between 1 and 65535.":
    "1～65535 のポート番号を指定してください。",
  "Must be an AWS region code, e.g. us-east-1.":
    "AWS リージョンコードを指定してください（例: us-east-1）。",
  "Named graph": "名前付きグラフ",
  "SPARQL Firewall: {status}": "SPARQL ファイアウォール: {status}",
  "SPARQL endpoint": "SPARQL エンドポイント",
  "SPARQL endpoint is required.": "SPARQL エンドポイントは必須です。",
  "A unique name for this source within the namespace. Ontology classes refer to it by this name (coa_import:dataSourceName).":
    "名前空間内で一意のデータソース名です。オントロジーのクラスはこの名前でソースを参照します（coa_import:dataSourceName）。",
  "Connect an RDF graph (Amazon Neptune) queried natively with SPARQL. There is no schema scan: registration checks the endpoint is reachable, and the classes come from an ontology you import that names this source.":
    "SPARQL でネイティブにクエリする RDF グラフ（Amazon Neptune）を接続します。スキーマのスキャンはありません。登録時にはエンドポイントに到達できることを確認し、クラスはこのソースを指定する、インポートしたオントロジーから取得します。",
  "Context Ontology Accelerator checks the endpoint is reachable and that it may call it. The source then becomes Approved (or Scan failed, with the reason). To answer questions from it, import an ontology whose classes name this source with coa_import:dataSourceName.":
    "Context Ontology Accelerator は、エンドポイントに到達でき、呼び出しが許可されていることを確認します。その後、ソースは「承認済み」（または理由付きの「スキャン失敗」）になります。このソースから質問に回答するには、クラスが coa_import:dataSourceName でこのソースを指定するオントロジーをインポートしてください。",
  "IAM (SigV4) with this deployment's roles — there is no username, password or secret. The cluster must have IAM authentication enabled and be in this AWS account.":
    "このデプロイのロールによる IAM（SigV4）認証です。ユーザー名、パスワード、シークレットはありません。クラスターで IAM 認証が有効になっており、この AWS アカウント内にある必要があります。",
  "Must be a host (db.cluster-x.us-east-1.neptune.amazonaws.com) or an https:// URL with optional port and path.":
    "ホスト（db.cluster-x.us-east-1.neptune.amazonaws.com）、またはポートとパスを任意で含む https:// URL を指定してください。",
  "Point at the graph's SPARQL endpoint. No schema is scanned — import an ontology that names this source afterwards.":
    "グラフの SPARQL エンドポイントを指定します。スキーマはスキャンされません。後で、このソースを指定するオントロジーをインポートしてください。",
  "Region used to sign requests. Leave blank for this deployment's region.":
    "リクエストの署名に使うリージョンです。このデプロイのリージョンを使う場合は空欄のままにしてください。",
  "The SPARQL store. Amazon Neptune is the only engine this release supports.":
    "SPARQL ストアです。このリリースで対応しているエンジンは Amazon Neptune のみです。",
  "The cluster endpoint holding the instance data. Queries run directly against it, signed with SigV4.":
    "インスタンスデータを保持するクラスターエンドポイントです。クエリは SigV4 で署名され、このエンドポイントに対して直接実行されます。",
  "The named graph holding this source's data. When set, every query is confined to it; leave blank if the data is in the default graph.":
    "このソースのデータを保持する名前付きグラフです。指定すると、すべてのクエリがこのグラフに限定されます。データがデフォルトグラフにある場合は空欄のままにしてください。",
  "only read-only queries are allowed":
    "読み取り専用のクエリのみ許可されています",
  "the query could not be checked safely": "クエリを安全に検査できませんでした",
  "the query reached outside the source's graph":
    "クエリがソースのグラフの外側を参照しました",
  "the result could not be bounded": "結果の上限を設定できませんでした",
  'Must be an absolute http(s) IRI without spaces or any of < > " { } | \\ ^ `.':
    '空白および < > " { } | \\ ^ ` のいずれも含まない、絶対 http(s) IRI を指定してください。',
  // A fragment metric's compiled SQL.
  "Compiled SQL": "コンパイル済み SQL",
  "The SQL this metric's fragment compiles to. Read-only: it follows the fragment.":
    "このメトリクスのフラグメントからコンパイルされた SQL。読み取り専用で、フラグメントに従います。",
  // SPARQL metric builder, view and edit.
  "Other class IRI…": "その他のクラス IRI…",
  "Choose the member class.": "メンバークラスを選択してください。",
  "Add at least one condition.": "条件を 1 つ以上追加してください。",
  "Every parameter needs a name.": "すべてのパラメーターに名前が必要です。",
  "Every condition needs a value or a parameter.":
    "すべての条件に値またはパラメーターが必要です。",
  is: "が次と一致",
  "a value": "値",
  "a parameter": "パラメーター",
  Comparator: "比較演算子",
  "Compare with": "比較対象",
  "Remove condition": "条件を削除",
  Measure: "メジャー",
  "COUNT counts the members; SUM, AVG, MIN and MAX aggregate a number each member has. AVG answers to 2 decimal places; SUM, MIN and MAX answer with the digits the values have, or at the scale the member dataset declares for the property.":
    "COUNT はメンバー数を数えます。SUM、AVG、MIN、MAX は各メンバーが持つ数値を集計します。AVG は小数点以下 2 桁で答えます。SUM、MIN、MAX は値が持つ桁数のまま答えるか、メンバーデータセットがそのプロパティに宣言したスケールで答えます。",
  "The property can't be added: {entity} has no class, so no member dataset is known.":
    "プロパティを追加できません。{entity} にクラスがないため、メンバーデータセットが分かりません。",
  "Measured property": "集計するプロパティ",
  "Choose a numeric property": "数値プロパティを選択",
  "The ontology gives this class no numeric property":
    "オントロジーにはこのクラスの数値プロパティがありません",
  "A metric named {name}, or its segment {segment}, already exists.":
    "メトリクス {name}、またはそのセグメント {segment} はすでに存在します。",
  "Choose the property to measure.": "集計するプロパティを選択してください。",
  "Conditions and parameters": "条件とパラメーター",
  "SQL metrics: each one a SELECT over a source table, built in Aggregation, written as raw SQL, or parameterized.":
    "SQL メトリクス: ソーステーブルに対する SELECT を集計ビルダーで作成、Raw SQL で記述、またはパラメーター化します。",
  "Graph metrics: each one counts the members of an entity's class that match conditions in the graph (SPARQL). Open one to read or edit it; evaluate it on the Evaluate page.":
    "グラフメトリクス: エンティティのクラスのうち、グラフ（SPARQL）上の条件に一致するメンバーを数えます。開いて定義を確認・編集し、評価ページで評価します。",
  "Aggregate metrics: COUNT, SUM, AVG, MIN or MAX over a dataset field, optionally filtered by a segment. Evaluate them on the Evaluate page.":
    "集計メトリクス: データセットのフィールドを COUNT、SUM、AVG、MIN、MAX で集計し、必要に応じてセグメントで絞り込みます。評価ページで評価します。",
  "No graph metrics in this namespace yet.":
    "この名前空間にはまだグラフメトリクスがありません。",
  "No aggregate metrics in this namespace yet.":
    "この名前空間にはまだ集計メトリクスがありません。",
  "SQL metric": "SQL メトリクス",
  "Graph metric": "グラフメトリクス",
  "Aggregate metric": "集計メトリクス",
  "The members this graph metric selects, and the inputs it takes.":
    "このグラフメトリクスが選択するメンバーと、受け取る入力です。",
  "SPARQL query": "SPARQL クエリ",
  Body: "本体",
  Form: "形式",
  "SUM and AVG leave out double and float properties, which the engine can't add exactly; MIN and MAX can use them.":
    "SUM と AVG では double と float のプロパティを除外します（エンジンが正確に加算できないため）。MIN と MAX では使えます。",
  "An entity named {name}, or its dataset {dataset}, already exists. Name the new entity differently.":
    "エンティティ {name}、またはそのデータセット {dataset} はすでに存在します。新しいエンティティに別の名前を付けてください。",
  "The namespace's definitions could not be read, so nothing was saved. Try again.":
    "名前空間の定義を読み込めなかったため、何も保存されていません。もう一度お試しください。",
  "The property can't be added: {entity} needs exactly one readable member dataset.":
    "プロパティを追加できません。{entity} には読み取り可能なメンバーデータセットがちょうど 1 つ必要です。",
  "The namespace changed while saving. Save again: the form reads it afresh.":
    "保存中に名前空間が変更されました。もう一度保存してください。フォームは最新の状態を読み込み直します。",
  "{field} was added to the dataset {dataset}, but the metric was not saved: {reason}":
    "{field} をデータセット {dataset} に追加しましたが、メトリクスは保存されませんでした: {reason}",
  Conditions: "条件",
  "Members match every condition. Conditions through the same relationship describe the same related item.":
    "メンバーはすべての条件に一致します。同じリレーションシップを経由する条件は、同じ関連アイテムを表します。",
  "Add a condition on…": "条件を追加…",
  "The ontology gives this class no properties":
    "オントロジーにはこのクラスのプロパティがありません",
  "Query preview": "クエリプレビュー",
  "The query the metric runs, with parameter defaults filled in. Read-only.":
    "メトリクスが実行するクエリ（パラメーターの既定値を代入済み）。読み取り専用です。",
  "A full SELECT ?{variable} WHERE { … }, run as written and marked custom; it is not composable. PREFIX, 'a', ';', ',' and && in FILTER work. Parameters appear as ?name.":
    "完全な SELECT ?{variable} WHERE { … }。記述どおりに実行され、カスタムとして扱われ、組み合わせはできません。PREFIX、'a'、';'、','、FILTER 内の && が使えます。パラメーターは ?name で表します。",
  "SELECT ?member WHERE { ?member <property IRI> ?value . FILTER (?value > ?threshold) }":
    "SELECT ?member WHERE { ?member <プロパティ IRI> ?value . FILTER (?value > ?threshold) }",
  "A graph metric is a segment: the members of a class that match conditions. The metric service checks it before saving.":
    "グラフメトリクスはセグメントです。条件に一致するクラスのメンバーを表します。メトリクスサービスが保存前にチェックします。",
  Definition: "定義",
  Aggregation: "集計",
  "Raw SPARQL": "Raw SPARQL",
  "Member class": "メンバークラス",
  "The class whose members the metric selects.":
    "メトリクスがメンバーを選択するクラス。",
  "Choose a class": "クラスを選択",
  "Loading classes": "クラスを読み込み中",
  "Graph metric {name} was not found.":
    "グラフメトリクス {name} が見つかりませんでした。",
  "Raw SPARQL (custom)": "Raw SPARQL（カスタム）",
  "COUNT of members": "メンバーの COUNT",
  "SUM of a property": "プロパティの SUM",
  "AVG of a property": "プロパティの AVG",
  "MIN of a property": "プロパティの MIN",
  "MAX of a property": "プロパティの MAX",
  "The related item's IRI": "関連アイテムの IRI",
  "A number": "数値",
  Text: "テキスト",
  "Raw SPARQL needs a full SELECT … WHERE { … }. To build from conditions, use Aggregation.":
    "Raw SPARQL には完全な SELECT … WHERE { … } が必要です。条件から作成するには「集計」を使用してください。",
  "Definition (JSON/YAML)": "定義 (JSON/YAML)",
  "Graph metric {name} saved.": "グラフメトリクス {name} を保存しました。",
  // SQL Aggregation and Raw SQL (E1, E2).
  "All rows (*)": "すべての行 (*)",
  "Choose a column": "列を選択",
  "Loading columns": "列を読み込み中",
  "This table has no columns": "このテーブルには列がありません",
  "Select a table first": "先にテーブルを選択してください",
  "COUNT may count all rows instead of a column.":
    "COUNT は列の代わりにすべての行を数えることもできます。",
  "Rows the metric counts must match every filter.":
    "メトリクスが対象とする行は、すべてのフィルターに一致する必要があります。",
  "Filter column": "フィルターの列",
  "Filter value": "フィルターの値",
  "A number or text": "数値またはテキスト",
  "Add filter": "フィルターを追加",
  "The SELECT the metric saves, in the chosen dialect. Read-only.":
    "メトリクスが保存する SELECT（選択した方言）。読み取り専用です。",
  "Tier 1 runs metrics as Trino SQL, so this Trino form is saved beside it, and it is the one that runs.":
    "Tier 1 はメトリクスを Trino SQL として実行するため、この Trino 形式も併せて保存され、実際に実行されるのはこちらです。",
  "SELECT SUM(o.total_amount) FROM orders o WHERE o.status = 'completed'":
    "SELECT SUM(o.total_amount) FROM orders o WHERE o.status = 'completed'",
  "Build the metric from its table: an aggregate of one column, over the rows that match the filters.":
    "テーブルからメトリクスを作成します。フィルターに一致する行について、1 つの列を集計します。",
  "A full SELECT that returns one value, per dialect. Tier 1 runs the TRINO one, or else the first, read as Trino SQL. Raw SQL is custom: it is not composable.":
    "1 つの値を返す完全な SELECT（方言ごと）。Tier 1 は TRINO のもの、なければ最初のものを Trino SQL として実行します。Raw SQL はカスタムで、組み合わせできません。",
  "The builder's Trino form no longer matches these rows, so saving drops it. Tier 1 will run the first row, the {dialect} SELECT, read as Trino SQL, where a backslash or a quote may read differently.":
    "ビルダーの Trino 形式はこれらの行と一致しなくなったため、保存時に削除されます。Tier 1 は最初の行（{dialect} の SELECT）を Trino SQL として実行します。バックスラッシュや引用符の読み方が変わることがあります。",
  "Raw SQL": "Raw SQL",
  "Choose the column to aggregate": "集計する列を選択してください",
  "A full SELECT is required, for example SELECT SUM(o.total_amount) FROM orders o.":
    "完全な SELECT が必要です。例: SELECT SUM(o.total_amount) FROM orders o。",
  // Import or paste a definition.
  "Import or paste a definition": "定義をインポートまたは貼り付け",
  "Fill the form": "フォームに入力",
  "Pasting is unavailable: the definition reader could not be loaded. Reload the page to try again.":
    "定義の読み取り機能を読み込めなかったため、貼り付けは使用できません。ページを再読み込みしてもう一度お試しください。",
  "Filled from an Ossie metric's measure. Its Ossie-only fields are not kept: check the table and dialect.":
    "Ossie メトリクスのメジャーから入力しました。Ossie 固有のフィールドは保持されません。テーブルと方言を確認してください。",
  "The file holds no metric.": "ファイルにメトリクスがありません。",
  "The file holds {count} metrics; paste one, or import the file instead.":
    "ファイルには {count} 件のメトリクスがあります。1 件だけ貼り付けるか、ファイルをインポートしてください。",
  "A metric record needs a name.": "メトリクスレコードには名前が必要です。",
  "A metric record needs an expression or a fragment.":
    "メトリクスレコードには式またはフラグメントが必要です。",
  "A metric record has no field {fields}.":
    "メトリクスレコードにフィールド {fields} はありません。",
  "An Ossie metric needs a name.": "Ossie メトリクスには名前が必要です。",
  "The Ossie metric's measure {measure} is not one aggregate of one field, so it cannot fill the form.":
    "Ossie メトリクスのメジャー {measure} は 1 つのフィールドの 1 つの集計ではないため、フォームに入力できません。",
  "The Ossie metric {name} carries a parameterized metric the console cannot read. Use Import instead.":
    "Ossie メトリクス {name} には、コンソールで読み取れないパラメーター化メトリクスが含まれています。代わりにインポートを使用してください。",
  // A form field's record key beside its label (E7).
  "· {key}": "· {key}",
  // A pasted definition in YAML (E6).
  "The definition is not valid JSON: {reason}":
    "定義が有効な JSON ではありません: {reason}",
  "The definition is not valid YAML: {reason}":
    "定義が有効な YAML ではありません: {reason}",
  "{field} is given twice; a key may appear only once.":
    "{field} が 2 回指定されています。キーは 1 回だけ指定できます。",
  "{field} reads as the same key as another key here; rename one of them.":
    "{field} は、ここにある別のキーと同じキーとして読み込まれます。どちらかの名前を変えてください。",
  "{field} uses an anchor or alias, which a YAML definition may not.":
    "{field} はアンカーまたはエイリアスを使っています。YAML の定義では使えません。",
  "{field} uses a merge key (<<), which a YAML definition may not.":
    "{field} はマージキー (<<) を使っています。YAML の定義では使えません。",
  "The definition gives the %YAML directive twice; give it once.":
    "定義で %YAML ディレクティブが 2 回指定されています。1 回だけ指定してください。",
  "The definition's %YAML {version} directive names a YAML version the server can't read; use 1.1, or leave the line out.":
    "定義の %YAML {version} ディレクティブは、サーバーが読み込めない YAML バージョンを指定しています。1.1 を指定するか、この行を削除してください。",
  "{field} has a tag, which a YAML definition may not use.":
    "{field} にタグが付いています。YAML の定義ではタグを使えません。",
  "{field} holds the number {number}, which the console can't keep exactly.":
    "{field} の数値 {number} は、コンソールでは正確に保持できません。",
  "{field} holds {number}, which is not a finite number.":
    "{field} の {number} は有限の数値ではありません。",
  "{field} holds {text}, which is not a valid date.":
    "{field} の {text} は有効な日付ではありません。",
  "A definition is one object (a mapping).":
    "定義は 1 つのオブジェクト (マッピング) です。",
  "Definition (JSON or YAML)": "定義 (JSON または YAML)",
  "A metric record, the one metric of a metric-record file, a COA-native segment, or an Ossie metric, in JSON or YAML.":
    "メトリクスレコード、メトリクスレコードファイル内の 1 件のメトリクス、COA-native のセグメント、または Ossie のメトリクス (JSON または YAML)。",
  // A metric's definition as its export writes it, and how it is defined (E1, E2, F1).
  Fragment: "フラグメント",
  "Aggregation, saved as SQL until fragments":
    "集計（フラグメント対応までは SQL として保存）",
  "Raw SQL (custom)": "Raw SQL（カスタム）",
  "This metric exactly as its export writes it: the same file an export of this one metric holds.":
    "エクスポートが書き出すとおりのこのメトリクスです。このメトリクス 1 件をエクスポートしたファイルと同じ内容です。",
  "Business vocabulary ({count})": "業務用語（{count}）",
  "Business vocabulary": "業務用語",
  "Edits apply to this proposal only. A re-induction builds its labels and variants from the source metadata again, so add lasting synonyms there.":
    "ここでの編集はこの提案にだけ反映されます。再誘導ではラベルと表記ゆれがデータソースのメタデータから改めて作られるため、残したい同義語はメタデータに追加してください。",
  "Apply the changes above before editing the vocabulary.":
    "業務用語を編集する前に、上の変更を適用してください。",
  "Vocabulary review is unavailable": "業務用語を確認できません",
  "The vocabulary could not be parsed": "業務用語を読み取れませんでした",
  "The vocabulary edit failed": "業務用語を編集できませんでした",
  "The edit could not be applied": "編集を適用できませんでした",
  Concept: "概念",
  Resource: "リソース",
  "Preferred labels": "優先ラベル",
  Variants: "表記ゆれ",
  "No variants": "表記ゆれなし",
  "Edit preferred label {label}": "優先ラベル {label} を編集",
  "Add language": "言語を追加",
  "Add language to {term}": "{term} に言語を追加",
  "Make preferred": "優先にする",
  "Make preferred {label}": "{label} を優先にする",
  "Reject variant {label}": "表記ゆれ {label} を却下",
  "Add variant": "表記ゆれを追加",
  "Add variant to {term}": "{term} に表記ゆれを追加",
  "Language tag": "言語タグ",
  "Use a BCP 47 tag such as ja or en. Leave blank for an untagged label.":
    "ja や en などの BCP 47 タグを入力します。言語タグを付けない場合は空欄にします。",
  "The proposal changed while this dialog was open. Close it and try again.":
    "このダイアログを開いている間に提案が変更されました。閉じてからやり直してください。",
  "This proposal can no longer be edited here. Close this dialog.":
    "この提案はここでは編集できなくなりました。このダイアログを閉じてください。",
  "Failed to parse Turtle document: {detail}":
    "Turtle ドキュメントを解析できませんでした: {detail}",
  "Failed to write Turtle document: {detail}":
    "Turtle ドキュメントを書き出せませんでした: {detail}",
  "This concept already has that preferred label":
    "この概念にはその優先ラベルがすでにあります",
  "This concept already has that variant":
    "この概念にはその表記ゆれがすでにあります",
  "The Turtle writer did not produce a result": "Turtle を書き出せませんでした",
  "A vocabulary label must not be blank": "ラベルを入力してください",
  "A vocabulary label must not contain unsafe invisible formatting controls":
    "ラベルに安全でない不可視の書式制御文字を含めることはできません",
  "A vocabulary label must not exceed {maximum} characters":
    "ラベルは {maximum} 文字以内で入力してください",
  '"{language}" is not a valid language tag':
    "「{language}」は有効な言語タグではありません",
  'This concept already has a preferred label for language "{language}"':
    "この概念には言語「{language}」の優先ラベルがすでにあります",
  "This concept already has an untagged preferred label":
    "この概念には言語タグのない優先ラベルがすでにあります",
  "A preferred label cannot also be added as a variant":
    "優先ラベルと同じものは表記ゆれとして追加できません",
  "Graph metric definitions are hidden for your role: you can see their names and parameters, not their queries.":
    "このロールではグラフメトリクスの定義は表示されません。名前とパラメーターは表示されますが、クエリは表示されません。",
  "List governed metric definitions in the namespace.":
    "名前空間内のガバナンス対象のメトリクス定義を一覧表示します。",
  "Describe available ontology classes, properties, and data source tables.":
    "利用可能なオントロジーのクラス、プロパティ、データソースのテーブルを説明します。",
  "End-to-end natural language query with tiered resolution.":
    "階層的な解決による、エンドツーエンドの自然言語クエリです。",
  "Translate a natural language query to SPARQL using the published ontology.":
    "公開済みのオントロジーを使って、自然言語のクエリを SPARQL に変換します。",
  "Retrieve semantically similar document chunks from the knowledge base.":
    "ナレッジベースから意味的に類似したドキュメントのチャンクを取得します。",
  "Traverse the semantic graph for entity relationships and context.":
    "セマンティックグラフをたどり、エンティティの関係とコンテキストを取得します。",
  "Get one metric definition of any kind by name, with a raw SQL metric's SQL beside it.":
    "名前を指定して任意の種類のメトリクス定義を 1 件取得します。raw SQL メトリクスにはその SQL も含まれます。",
  "Validate a metric definition without saving it.":
    "メトリクス定義を保存せずに検証します。",
  "Create a governed metric definition in the namespace.":
    "名前空間にガバナンス対象のメトリクス定義を作成します。",
  "Replace an existing metric definition.":
    "既存のメトリクス定義を置き換えます。",
  "Show the SQL or SPARQL a governed metric call would run, without running it.":
    "ガバナンス対象のメトリクス呼び出しが実行する SQL または SPARQL を、実行せずに表示します。",
  "Updated to {version}: {replayed} change(s) replayed, {skipped} skipped.":
    "{version} に更新しました: {replayed} 件の変更を再適用し、{skipped} 件をスキップしました。",
  "Updated to {version}: {replayed} change(s) replayed.":
    "{version} に更新しました: {replayed} 件の変更を再適用しました。",
  "Update without the checked changes": "チェックした変更を除いて更新",
  "A newer version was published after this draft was built. Update the draft to the latest version, review it, and accept again.":
    "このドラフトの作成後に新しいバージョンが公開されました。ドラフトを最新バージョンに更新し、内容を確認してから再度承認してください。",
  "Open the Ontology designer to update it.":
    "オントロジーデザイナーを開いて最新バージョンに更新してください。",
  "A newer ontology version was published after this draft was built. Update the draft to the latest version in the {studio}, review the result, and accept again.":
    "このドラフトの作成後に新しいオントロジーバージョンが公開されました。{studio}でドラフトを最新バージョンに更新し、結果を確認してから再度承認してください。",
  "Updated to v{version}": "v{version} に更新しました",
  "Updated to no version": "バージョンなしに更新しました",
  "Update to the latest version first": "先に最新バージョンに更新してください",
  "Update to the latest version": "最新バージョンに更新",
  "Change {index}": "変更 {index}",
  "SQL query used": "使用された SQL クエリ",
  "Database queries use this version within a few minutes.":
    "データベースクエリは数分以内にこのバージョンを使用します。",
  "Ontology › Induction › Versions": "オントロジー › 誘導 › バージョン",
  // Ontology designer: its help panel, the Accept tooltip and the accept's flash.
  "Ontology designer help": "オントロジーデザイナーのヘルプ",
  "Close Ontology designer help": "オントロジーデザイナーのヘルプを閉じる",
  "Info about the Ontology designer": "オントロジーデザイナーについての情報",
  "About the Ontology designer": "オントロジーデザイナーについて",
  Editing: "編集",
  "Right-click a class in the graph to add a subclass or a relationship, rename it or delete it. Click a class to edit it, its attributes and its relationships in the Inspector. Shift-click several classes to delete them together, or two of them to merge one into the other.":
    "グラフでクラスを右クリックすると、サブクラスやリレーションシップの追加、名前の変更、削除ができます。クラスをクリックすると、そのクラスと属性、リレーションシップをインスペクターで編集できます。Shift キーを押しながら複数のクラスをクリックすると、まとめて削除できます。2 つ選んだ場合は、一方をもう一方に統合することもできます。",
  "Undo, Redo and History": "「元に戻す」「やり直す」と履歴",
  "Undo and Redo step through your changes. The History tab lists the draft's revisions, newest first, with what each one changed, who made it and when.":
    "「元に戻す」と「やり直す」で、変更を 1 つずつ取り消したりやり直したりできます。「履歴」タブには、ドラフトのリビジョンが新しい順に、それぞれの変更内容、変更した人、日時とともに表示されます。",
  "Ask the assistant to review part of the ontology or to make a change. The classes selected in the graph go with your message; ✕ on the Context line under the box leaves them out until the selection changes. The assistant does not change the draft itself. It proposes change sets: Show on graph previews one, Apply all or Apply selected applies it as one revision, and Discard drops it.":
    "アシスタントに、オントロジーの一部のレビューや変更を依頼できます。グラフで選択しているクラスは、メッセージと一緒に送られます。入力欄の下の「コンテキスト」行で ✕ を選ぶと、選択が変わるまでそれらを送りません。アシスタントがドラフトを直接変更することはなく、変更セットを提案します。「グラフに表示」でプレビューし、「すべて適用」または「選択した項目を適用」で 1 つのリビジョンとして適用し、「破棄」でその変更セットを破棄します。",
  "The Query tab runs read-only queries on the target chosen above the box. Insert sample puts a query that returns rows in the box, and Ask the assistant asks for help with the one in it.":
    "「クエリ」タブでは、入力欄の上で選んだ対象に読み取り専用のクエリを実行します。「サンプルを挿入」を選ぶと、行を返すクエリが入力欄に入ります。「アシスタントに質問」を選ぶと、入力欄のクエリについてアシスタントに手伝ってもらえます。",
  "Query targets": "クエリの対象",
  "SPARQL on the draft's classes, attributes and relationships. The draft holds no data rows, so a query on it shows what the draft can express, not what the data holds.":
    "ドラフトのクラス、属性、リレーションシップに対する SPARQL です。ドラフトにはデータ行がないため、ドラフトへのクエリでわかるのは、データの内容ではなく、ドラフトで表現できる内容です。",
  "Cypher on the entities and facts extracted from the documents, in the namespace's lexical graph.":
    "名前空間の語彙グラフにある、ドキュメントから抽出したエンティティとファクトに対する Cypher です。",
  "SPARQL on the live rows of the source databases, through the VKG, with your own table grants. The VKG maps the active version, not this draft. If your role can view the namespace's sources, the result also shows the SQL query used.":
    "VKG を通して、ソースデータベースのライブの行に対して自分のテーブル権限で実行する SPARQL です。VKG がマッピングするのは、このドラフトではなくアクティブなバージョンです。ロールで名前空間のデータソースを閲覧できる場合は、結果に使用された SQL クエリも表示されます。",
  "When a newer version is published": "新しいバージョンが公開されたとき",
  "If another version is published after the draft was built, Accept is off until you update the draft. Update to the latest version merges the proposal onto the newest version again and replays your changes on it. Changes that no longer apply are listed, and you can update without them.":
    "ドラフトの作成後に別のバージョンが公開されると、ドラフトを更新するまで「承認」は使えません。「最新バージョンに更新」を選ぶと、提案を最新バージョンにマージし直し、その上で変更を再適用します。適用できなくなった変更は一覧に表示され、それらを除いて更新できます。",
  "Full screen hides the console's top bar, breadcrumbs and side navigation, so the designer fills the window. Exit full screen brings them back.":
    "「全画面表示」を選ぶと、コンソールの上部バー、パンくずリスト、サイドナビゲーションが非表示になり、デザイナーがウィンドウ全体に表示されます。「全画面表示を終了」で元に戻ります。",
  "A newer version was published. Update to the latest version first.":
    "新しいバージョンが公開されました。先に最新バージョンに更新してください。",
  "View versions": "バージョンを表示",
  "Deploying v{version}…": "v{version} をデプロイ中…",
  "The deployment of v{version} is still running.":
    "v{version} のデプロイはまだ実行中です。",
  "The deployment of v{version} failed.":
    "v{version} のデプロイに失敗しました。",
  "v{version} is deployed.": "v{version} をデプロイしました。",
  // Versions tab: its description and help panel.
  "Info about versions": "バージョンについての情報",
  "Versions help": "バージョンのヘルプ",
  "Close versions help": "バージョンのヘルプを閉じる",
  "About versions": "バージョンについて",
  "Deploy, redeploy and roll back": "デプロイ、再デプロイ、ロールバック",
  "If a version removes classes that governed metrics link to, the deploy dialog lists those metrics, and you have to confirm that they will break before you can deploy.":
    "ガバナンス対象のメトリクスがリンクしているクラスをバージョンが削除する場合は、デプロイのダイアログにそれらのメトリクスが表示されます。メトリクスが壊れることを確認するまで、デプロイできません。",
  "How long a deployment takes": "デプロイにかかる時間",
  "A namespace runs one deployment at a time.":
    "名前空間で同時に実行できるデプロイは 1 つだけです。",
  // Ontology designer: the chat's placeholder on a Mac, and the empty chat and Questions tab.
  "Ask the assistant to review or change the draft… (⌘+Enter sends)":
    "ドラフトのレビューや変更をアシスタントに依頼…（⌘+Enter で送信）",
  "Write a question below and choose Add question, or choose Suggest questions to have the assistant suggest some from this draft and the documents. Then choose Check to test one against this draft.":
    "下に質問を入力して「質問を追加」を押すか、「質問を提案」を押してこのドラフトとドキュメントから質問をアシスタントに提案させます。続けて「チェック」を押すと、このドラフトで質問を検証できます。",
  "No questions yet.": "質問はまだありません。",
  // Ontology designer: competency questions the assistant suggests (Questions tab and Chat tab).
  "Suggest questions": "質問を提案",
  "The assistant is still working on another message; ask for suggestions again when it is done.":
    "アシスタントはまだ別のメッセージを処理しています。終わってから、もう一度提案を依頼してください。",
  "Suggested questions": "提案された質問",
  "None is saved until you add it. Added questions appear in the Questions tab.":
    "追加するまで保存されません。追加した質問は「質問」タブに表示されます。",
  'Add question "{question}"': "質問「{question}」を追加",
  "Added to the questions": "質問に追加済み",
  "Add all": "すべて追加",
  "Suggest questions asks the assistant for 3 to 5 questions from the draft's classes, relationships, attributes and table mappings, and from the documents. It does not read the database's rows. The questions show in the Chat tab, and none is saved until you add it.":
    "「質問を提案」は、ドラフトのクラス、リレーションシップ、属性、テーブルマッピングとドキュメントから、質問を 3〜5 個アシスタントに提案させます。データベースの行は読みません。質問は「チャット」タブに表示され、追加するまでどれも保存されません。",
  // The accept's result: {version} is the published version, linked to its page.
  "Published as version {version}.":
    "バージョン {version} として公開しました。",
  "Published as version {version}, but not deployed.":
    "バージョン {version} として公開しましたが、デプロイはされていません。",
  // The empty chat, and a change set previewed on the graph.
  "The graph shows a preview of this change set. The draft stays as it is until you apply it.":
    "グラフにこの変更セットのプレビューを表示しています。適用するまで、ドラフトは変更されません。",
  // The line at the top of the Inspector, Chat, Checks, Query and History tabs.
  "Edit the class selected in the graph, its attributes and its relationships. Mappings are read-only here.":
    "グラフで選択したクラスと、その属性とリレーションシップを編集できます。マッピングは、ここでは読み取り専用です。",
  // The designer's help: the Inspector.
  "The Inspector edits the class selected in the graph: its label and description, its parents and subclasses, its attributes and relationships, and its grounding. Open an attribute or a relationship from its class to edit its label, description, domain, and datatype or range. Change IRI and Delete are in the Actions menu. The Inspector shows mappings but does not edit them.":
    "インスペクターでは、グラフで選択したクラスのラベルと説明、親クラスとサブクラス、属性とリレーションシップ、グラウンディングを編集できます。クラスから属性やリレーションシップを開くと、そのラベル、説明、ドメイン、データ型または範囲を編集できます。「IRI を変更」と削除は「アクション」メニューにあります。マッピングは表示されますが、インスペクターでは編集できません。",
  // A version's page: its header, summary, tabs and the not-found state.
  "Back to versions": "バージョン一覧に戻る",
  "Version not found": "バージョンが見つかりません",
  "This namespace has no version {version}.":
    "この名前空間にはバージョン {version} がありません。",
  "Could not load deployments": "デプロイを読み込めませんでした",
  "Version summary": "バージョンの概要",
  Deployment: "デプロイ",
  "No deployments to show.": "表示できるデプロイはありません。",
  "Requested by": "要求者",
  Started: "開始日時",
  // The Versions help.
  "With Deploy immediately checked, accepting also deploys the new version as soon as it is published. Otherwise, deploy it from its page.":
    "「すぐにデプロイ」をオンにして承認すると、新しいバージョンは公開されるとすぐにデプロイされます。オフにした場合は、そのバージョンのページからデプロイしてください。",
  // The Induction page's warnings about a source re-scanned after its induction.
  "Induce the source again and open the new proposal in the Ontology designer before you accept it. Accepting merges it onto the newest version: a table dropped at the source keeps its class but loses its mapping, an edited label gets the table or column name added next to it, and classes deleted or merged in the designer come back. In the designer, delete the classes of dropped tables and check what came back, then accept.":
    "データソースを誘導し直し、新しい提案を承認する前にオントロジーデザイナーで開いてください。承認すると、提案は最新バージョンにマージされます。データソースから削除されたテーブルのクラスは残りますが、そのマッピングはなくなります。ラベルを編集した用語には、テーブル名または列名のラベルがもう 1 つ追加され、デザイナーで削除または統合したクラスは元に戻ります。デザイナーでは、データソースから削除されたテーブルのクラスを削除し、元に戻ったものを確認してから承認してください。",
  "To start over instead, open the induced ontology in Explorer and choose Delete ontology. That also removes the classes other sources accepted into it, retires its versions and discards its Ontology designer edits; nothing is served until a new proposal is accepted and deployed.":
    "最初からやり直す場合は、エクスプローラーで誘導オントロジーを開き、「オントロジーを削除」を選んでください。他のソースがこのオントロジーに承認したクラスも削除され、そのバージョンは廃止され、オントロジーデザイナーでの編集も破棄されます。新しい提案を承認してデプロイするまで、代わりに提供されるものはありません。",
  "The pending proposal was built on the older source, so accepting it won't include the re-scan's changes. A new induction can't start while it is pending: cancel it on its page (Cancel proposal, under Actions), then induce the source again and accept the new proposal.":
    "保留中の提案は以前のデータソースに基づいているため、承認しても再スキャンの変更は含まれません。この提案が保留中の間は、新しい誘導を開始できません。提案のページで「アクション」の「提案をキャンセル」を選んでキャンセルしてから、データソースを誘導し直し、新しい提案を承認してください。",
  // The Versions tab's description and its help.
  "Accepting a proposal publishes a new version. Edits in the Ontology designer, deploys and rollbacks never create one. Deploying a version makes it live: it is marked Active, and answers use it. Rolling back deploys an older version and does not undo changes to your data or infrastructure.":
    "提案を承認すると、新しいバージョンが公開されます。オントロジーデザイナーでの編集、デプロイ、ロールバックでバージョンが作成されることはありません。バージョンをデプロイすると、そのバージョンが提供されるようになり、「アクティブ」と表示されて回答に使われます。ロールバックでは古いバージョンがデプロイされ、データやインフラストラクチャへの変更は元に戻りません。",
  "Edits in the Ontology designer, deploys and rollbacks never create a version. You can edit only a proposal in review, not a published version.":
    "オントロジーデザイナーでの編集、デプロイ、ロールバックでバージョンが作成されることはありません。編集できるのはレビュー中の提案だけで、公開済みのバージョンは編集できません。",
  "Inducing a source again can overwrite earlier edits made in the Ontology designer. To keep them, open the new proposal in the designer and redo the edits it overwrote before you accept it.":
    "データソースを誘導し直すと、以前にオントロジーデザイナーで行った編集が上書きされることがあります。編集を残すには、承認する前に新しい提案をデザイナーで開き、上書きされた編集をやり直してください。",
  "Metric definition warning": "メトリクス定義の警告",
  "More than one definition uses the name “{name}”. This answer uses the definition selected by Evaluate.":
    "「{name}」という名前の定義が複数あります。この回答には評価で選択された定義が使われています。",
  "Diagnostic for {metric} ({code}): {message}":
    "{metric} の診断（{code}）：{message}",
  "List metric definitions in the namespace.":
    "名前空間内のメトリクス定義を一覧表示します。",
  "Create a metric definition in the namespace.":
    "名前空間にメトリクス定義を作成します。",
  "Show the SQL or SPARQL a metric call would run, without running it.":
    "メトリクス呼び出しが実行する SQL または SPARQL を、実行せずに表示します。",
  "List visible namespaces without selecting, ranking, or recommending one.":
    "参照可能な名前空間を、選択・順位付け・推奨をせずに一覧表示します。",
  "Delete a metric of any kind by name.":
    "種類を問わず、メトリクスを名前で削除します。",
  "List the SQL and Graph model entities, segments and metrics the caller may read.":
    "呼び出し元が読み取れる SQL モデルとグラフモデルのエンティティ、セグメント、メトリクスを一覧表示します。",
  "Answer a structured SQL or Graph metric call under the caller's current grants.":
    "構造化された SQL またはグラフのメトリクス呼び出しに、呼び出し元の現在の許可の範囲で回答します。",
  "Validate inline SQL or Graph model documents without writing or publishing.":
    "インラインの SQL またはグラフのモデルドキュメントを、書き込みや公開をせずに検証します。",
  "Import inline SQL or Graph model documents atomically.":
    "インラインの SQL またはグラフのモデルドキュメントを一括でインポートします。",
  "List the caller's readable SQL and Graph segments.":
    "呼び出し元が読み取れる SQL とグラフのセグメントを一覧表示します。",
  "Read a SQL or Graph segment by its stable id.":
    "SQL またはグラフのセグメントを固定 ID で読み取ります。",
  "Delete a segment by id.": "セグメントを ID で削除します。",
  "Opt-in: only with mcp_metric_write_tools":
    "オプトイン: mcp_metric_write_tools を設定した場合のみ",
  Always: "常時",
  "A working setup returns a list of metrics for the namespace you chose.":
    "設定が正しく動作すると、選択した名前空間のメトリクス一覧が返されます。",
  "Definition mode": "定義モード",
  "Definition format": "定義形式",
  "The ontology could not be loaded: {message}. Retry to load the class and property choices.":
    "オントロジーを読み込めませんでした: {message}。クラスとプロパティの候補を読み込むには再試行してください。",
  "It is removed from this namespace. This cannot be undone.":
    "この名前空間から削除されます。この操作は元に戻せません。",
  "Choose the data source in this namespace for datasets imported from another tool. A file exported from COA names its own sources.":
    "他のツールからインポートするデータセットの格納先として、この名前空間のデータソースを選択してください。COA からエクスポートしたファイルは自身のソースを指定します。",
  "SQL metrics": "SQL メトリクス",
  "No SQL metrics have been defined yet. Create a metric, or import an OSI or Ossie 0.2 file.":
    "SQL メトリクスはまだ定義されていません。メトリクスを作成するか、OSI または Ossie 0.2 ファイルをインポートしてください。",
  "Parameterized SQL metric": "パラメーター化 SQL メトリクス",
  "This metric's member definition, parameters and dimensions are read-only here. Saving updates its metadata. Use the metrics API to change the definition.":
    "このメトリクスのメンバー定義、パラメーター、ディメンションはここでは読み取り専用です。保存するとメタデータが更新されます。定義を変更するには、メトリクス API を使用してください。",
  " These metrics are not included in the JSON export. Export them using OSI 1.0.":
    "これらのメトリクスは JSON エクスポートに含まれません。OSI 1.0 でエクスポートしてください。",
  "Metrics run as Trino SQL. The Trino expression is used when present; otherwise the first expression is read as Trino SQL.":
    "メトリクスは Trino SQL として実行されます。Trino の式がある場合はその式を使用し、ない場合は最初の式を Trino SQL として解釈します。",
  "The Trino expression no longer matches these rows and will be removed on save. The metric will run the first row, the {dialect} SELECT, as Trino SQL; backslashes and quotes may be interpreted differently.":
    "Trino の式が現在の行と一致しなくなったため、保存時に削除されます。メトリクスは最初の行の {dialect} SELECT を Trino SQL として実行します。バックスラッシュや引用符の解釈が異なる場合があります。",
  "A full SELECT that returns one value, per dialect. It runs as Trino SQL, using the Trino expression when present or the first expression otherwise. Raw SQL runs independently; other metrics cannot reuse its calculation.":
    "各方言で 1 つの値を返す完全な SELECT です。Trino の式がある場合はその式を使用し、ない場合は最初の式を Trino SQL として実行します。Raw SQL は独立して実行され、他のメトリクスでその計算を再利用することはできません。",
  "Parameter {name}: {message}": "パラメーター {name}: {message}",
  "Parameter {name} — {field}: {message}":
    "パラメーター {name} — {field}: {message}",
  "Remove condition {number}": "条件 {number} を削除",
  "Remove filter {number}": "フィルター {number} を削除",
  "Remove parameter {name}": "パラメーター {name} を削除",
  "Remove parameter {number}": "パラメーター {number} を削除",
  "{property} is “{value}”": "{property} が「{value}」",
  "{property} is not “{value}”": "{property} が「{value}」以外",
  "{property} contains “{value}”": "{property} に「{value}」を含む",
  "{property} does not contain “{value}”": "{property} に「{value}」を含まない",
  "any field contains “{value}”": "いずれかの項目に「{value}」を含む",
  "no field contains “{value}”": "どの項目にも「{value}」を含まない",
  "Delete 1 selected metric": "選択中の 1 件のメトリクスを削除",
  "Delete the 1 metric matching: {filter}":
    "一致する 1 件のメトリクスを削除: {filter}",
  "Permanently delete 1 selected metric? This action cannot be undone.":
    "選択中の 1 件のメトリクスを完全に削除しますか？この操作は元に戻せません。",
  "Export 1 selected metric": "選択中の 1 件のメトリクスをエクスポート",
  "Export the 1 metric matching: {filter}":
    "一致する 1 件のメトリクスをエクスポート: {filter}",
  "“{name}” can't be deleted because other metric definitions use it. Remove it from them first.":
    "「{name}」は他のメトリクス定義で使われているため削除できません。先にそれらの定義から外してください。",
  "Nothing was deleted: other metric definitions use some of these metrics. Remove them from those definitions first.":
    "何も削除されませんでした: これらのメトリクスの一部が他のメトリクス定義で使われています。先にそれらの定義から外してください。",
  "Withheld for your role.": "あなたのロールでは表示されません。",
  "No ontology classes linked.": "オントロジークラスはリンクされていません。",
  High: "高",
  Medium: "中",
  Low: "低",
  "Confidence: {band}": "信頼度: {band}",
  // The rest of the version lifecycle's terms and the actions the help panels
  // and dialogs name; the other terms are with the proposal page's entries.
  "A version of a deleted ontology. It stays in the list as history and cannot be deployed.":
    "削除されたオントロジーのバージョンです。履歴として一覧に残りますが、デプロイできません。",
  "Make a version newer than the active one active.":
    "アクティブなバージョンより新しいバージョンをアクティブにします。",
  "Make an older version active. No version is created or removed.":
    "古いバージョンをアクティブにします。バージョンが作成されたり削除されたりすることはありません。",
  "Run the active version's deployment again, for example to finish a partial deployment.":
    "アクティブなバージョンのデプロイをもう一度実行します。たとえば、途中で止まったデプロイを完了させるときに使います。",
  Deploy: "デプロイ",
  "Roll back": "ロールバック",
  Redeploy: "再デプロイ",
  // Versions tab: Active and Latest, each version's status and its changes.
  "Active, Latest": "アクティブ、最新",
  "None (nothing is served)": "なし（何も提供されていません）",
  "{version} (served)": "{version}（提供中）",
  "None (the next version starts a new history)":
    "なし（次のバージョンから新しい履歴が始まります）",
  "{version} (the next version starts from here)":
    "{version}（次のバージョンはここから始まります）",
  "Changes from base version": "ベースのバージョンからの変更",
  "First version": "最初のバージョン",
  "From v{version}: {changes}": "v{version} から: {changes}",
  "From v{version}: no changes": "v{version} から: 変更なし",
  "classes {classes}; properties {properties}":
    "クラス（{classes}）、プロパティ（{properties}）",
  "classes {counts}": "クラス（{counts}）",
  "properties {counts}": "プロパティ（{counts}）",
  "{count} added": "{count} 件追加",
  "{count} removed": "{count} 件削除",
  "{count} changed": "{count} 件変更",
  // The deployment steps, the failed step and the deployment alerts.
  "Prepare ontology": "オントロジーを準備",
  "Switch served ontology": "提供するオントロジーを切り替え",
  "Update search index": "検索インデックスを更新",
  "Record active version": "アクティブなバージョンを記録",
  "Publish database query files": "データベースクエリ用のファイルを公開",
  "Reload database queries": "データベースクエリを再読み込み",
  "The deployment stopped here, before it changed what is served.":
    "デプロイは、提供中の内容を変更する前にここで停止しました。",
  "The deployment stopped here, after it began to change what is served.":
    "デプロイは、提供中の内容の変更を始めた後にここで停止しました。",
  "v{version}'s deployment stopped partway, so parts of what is served may still be from the old version. Redeploy v{version} to finish.":
    "v{version} のデプロイが途中で止まったため、提供中の内容の一部がまだ古いバージョンのままの可能性があります。v{version} を再デプロイして完了してください。",
  // The deploy, rollback and redeploy dialog.
  "v{version} becomes active. Answers use it within a few minutes.":
    "v{version} がアクティブになります。数分以内に回答に使われます。",
  "v{version} is deployed again. Answers use it within a few minutes.":
    "v{version} をもう一度デプロイします。数分以内に回答に使われます。",
  "No version is created or removed, and the next version still starts from Latest (v{latest}). To drop the changes made after v{version}, revert them in a designer draft.":
    "バージョンが作成されたり削除されたりすることはなく、次のバージョンも引き続き「最新」（v{latest}）から始まります。v{version} より後の変更を取り除くには、デザイナーのドラフトで元に戻してください。",
  // A version's page: its header, summary, Changes and Deployment tabs, and its help.
  "Published {time} by {user}": "{time} に {user} が公開",
  "Published {time}": "{time} に公開",
  "Info about the version summary": "バージョンの概要についての情報",
  "Version source": "作成元",
  "Changes from {version}": "{version} からの変更",
  "First version: every term is added":
    "最初のバージョン: すべての用語が追加されています",
  "Recent deployments": "最近のデプロイ",
  "Info about deployments": "デプロイについての情報",
  "Up to three recent deployments of v{version}: the latest one, the one serving now, and the one started when v{version} was published. Older deployments are not shown.":
    "v{version} の最近のデプロイを最大 3 件表示します。最新のデプロイ、現在提供中のデプロイ、v{version} の公開時に開始されたデプロイです。それより前のデプロイは表示されません。",
  "Latest deployment": "最新のデプロイ",
  "Serving now": "現在提供中",
  "At publish": "公開時",
  "Version page help": "バージョンのページのヘルプ",
  "Close version page help": "バージョンのページのヘルプを閉じる",
  "About the version page": "バージョンのページについて",
  "This page shows one version: its status, where it came from, the terms it changed and its recent deployments. Deploy it, roll back to it or redeploy it from the page's header.":
    "このページには、1 つのバージョンについて、ステータス、作成元、変更した用語、最近のデプロイが表示されます。ページのヘッダーから、そのバージョンをデプロイ、ロールバック、または再デプロイできます。",
  "Download all (.zip) saves every file of the version in one folder, with manifest.json, which lists each file's size and SHA-256 checksum. Each file is checked against them before the zip is saved. The menu next to it downloads one file at a time.":
    "「すべてダウンロード（.zip）」では、バージョンのすべてのファイルを、各ファイルのサイズと SHA-256 チェックサムを記載した manifest.json とともに 1 つのフォルダーに保存します。zip を保存する前に、各ファイルがこれらと一致することを確認します。横のメニューからは、ファイルを 1 つずつダウンロードできます。",
  "The proposal the version was published from, or Existing ontology for a version that holds the ontology the namespace had before it used versions.":
    "そのバージョンの公開元になった提案です。名前空間がバージョンを使い始める前のオントロジーを保持するバージョンでは「既存のオントロジー」と表示されます。",
  // The Versions help and the version page's help: the sections both share.
  "A version is a snapshot of the ontology, its mappings and the files the VKG loads for database queries.":
    "バージョンは、オントロジー、そのマッピング、そして VKG がデータベースクエリのために読み込むファイルのスナップショットです。",
  "Version lifecycle": "バージョンのライフサイクル",
  "Published (Latest)": "公開済み（最新）",
  "Side paths": "その他の経路",
  "Roll back makes an older version active.":
    "ロールバックすると、古いバージョンがアクティブになります。",
  "Deleting the ontology retires its versions.":
    "オントロジーを削除すると、そのバージョンは廃止されます。",
  Definitions: "用語の定義",
  "Each version shows one status: Active, Latest, Published or Retired, as defined above. A version that is both Active and Latest shows both. While a deployment or a publish concerns a version, its status shows that instead:":
    "各バージョンには、上で定義した「アクティブ」「最新」「公開済み」「廃止」のいずれか 1 つのステータスが表示されます。「アクティブ」かつ「最新」のバージョンには、その両方が表示されます。デプロイや公開がそのバージョンに関係している間は、代わりに次のステータスが表示されます。",
  "A deployment of the version is running.":
    "そのバージョンのデプロイを実行中です。",
  "A deployment of the version stopped partway, so parts of what is served may still be from the old version. Redeploy finishes it.":
    "そのバージョンのデプロイが途中で止まったため、提供中の内容の一部がまだ古いバージョンのままの可能性があります。再デプロイすると完了します。",
  "The version's latest deployment stopped before it switched the served ontology. What the namespace serves did not change.":
    "そのバージョンの最新のデプロイは、提供するオントロジーを切り替える前に停止しました。名前空間が提供する内容は変わっていません。",
  "The version's snapshot is being saved. It can be deployed once it is published.":
    "そのバージョンのスナップショットを保存中です。公開されるとデプロイできます。",
  "The version's snapshot could not be saved, so it cannot be deployed. Its page says why.":
    "そのバージョンのスナップショットを保存できなかったため、デプロイできません。理由はそのバージョンのページに表示されます。",
  "A version's changes are the terms it added, removed or changed compared with its base version: the version its changes were applied to, which was Latest when it was published. The first version, and the first after the ontology is deleted, has no base version, so every term is added.":
    "バージョンの変更とは、ベースのバージョンと比べて追加、削除、変更された用語のことです。ベースのバージョンとは、そのバージョンの変更が適用されたバージョンで、公開された時点の「最新」です。最初のバージョンと、オントロジーの削除後の最初のバージョンにはベースのバージョンがないため、すべての用語が追加として扱われます。",
  "Answers use the active version. Deploy, Roll back and Redeploy each replace the served ontology graph, its search embeddings and the VKG files with the version, which becomes the active one.":
    "回答にはアクティブなバージョンが使われます。「デプロイ」「ロールバック」「再デプロイ」はいずれも、提供中のオントロジーグラフ、その検索用の埋め込み、VKG ファイルを対象のバージョンに置き換え、そのバージョンがアクティブになります。",
  "A rollback does not undo changes to your data, and unlike a CloudFormation rollback, it does not roll back infrastructure. To serve a newer version again, deploy it.":
    "ロールバックしても、データへの変更は元に戻らず、CloudFormation のロールバックとは異なり、インフラストラクチャもロールバックされません。より新しいバージョンを再び提供するには、そのバージョンをデプロイしてください。",
  "After a rollback, the next version still starts from Latest, not from the active version. To drop the changes made after the active version, revert them in a designer draft before you accept.":
    "ロールバックした後も、次のバージョンはアクティブなバージョンではなく「最新」から始まります。アクティブなバージョンより後の変更を取り除くには、承認する前にデザイナーのドラフトで元に戻してください。",
  "A deployment runs these steps in order:":
    "デプロイでは、次の手順が順番に実行されます。",
  "Loads the version into a separate staging graph. Nothing served changes yet.":
    "バージョンを別のステージング用グラフに読み込みます。この時点では、提供中の内容は何も変わりません。",
  "Replaces the served ontology graph with the staging graph in one update, and marks the version active.":
    "提供中のオントロジーグラフを 1 回の更新でステージング用グラフに置き換え、そのバージョンをアクティブにします。",
  "Computes search embeddings for the version's terms and replaces the previous ones.":
    "バージョンの用語の検索用埋め込みを計算し、以前の埋め込みと置き換えます。",
  "Records the version as the namespace's served ontology.":
    "そのバージョンを、名前空間が提供するオントロジーとして記録します。",
  "Copies the version's mapping and ontology files to where the VKG loads them.":
    "バージョンのマッピングファイルとオントロジーファイルを、VKG が読み込む場所にコピーします。",
  "Tells the VKG to reload. It serves the version a few minutes later.":
    "VKG に再読み込みを指示します。VKG は数分後にそのバージョンを提供します。",
  "Each step is retried and checkpointed. If a step still fails, the deployment stops there. A failure before Switch served ontology leaves the served ontology unchanged. Once the switch may have happened, a failure marks the version Partially deployed, and Redeploy finishes the job.":
    "各手順は再試行され、進行状況が記録されます。それでも手順が失敗すると、デプロイはそこで停止します。「提供するオントロジーを切り替え」より前に失敗した場合、提供中のオントロジーは変わりません。切り替えが行われた可能性がある段階で失敗した場合は、そのバージョンが「一部のみデプロイ済み」と表示され、再デプロイすると完了します。",
  "Search embeddings are not versioned: only the served version has them, and a rollback recomputes them.":
    "検索用の埋め込みはバージョンごとには保存されません。埋め込みがあるのは提供中のバージョンだけで、ロールバックすると計算し直されます。",
  "A deployment usually finishes in about 30 seconds for a small ontology and takes longer for a larger one. Database queries use the version within a few minutes after the deployment ends.":
    "小さなオントロジーのデプロイは通常 30 秒ほどで完了し、大きなオントロジーではさらに時間がかかります。データベースクエリは、デプロイの完了から数分以内にそのバージョンを使用します。",
  "After the ontology is deleted, the next proposal you accept starts a new history. Its version has no base version, and once it is deployed, the namespace serves an ontology again.":
    "オントロジーを削除した後は、次に承認する提案から新しい履歴が始まります。そのバージョンにはベースのバージョンがなく、デプロイすると、名前空間は再びオントロジーを提供します。",
  "Choose a version number to open its page: where the version came from, each term it added, removed or changed compared with its base version, and its recent deployments.":
    "バージョン番号を選ぶと、そのバージョンのページが開きます。作成元、ベースのバージョンと比べて追加、削除、変更された各用語、そして最近のデプロイを確認できます。",
  // The designer on a read-only draft, its Latest and Active notice and the
  // notice that a newer version was published.
  "Ontology designer: {label} ({id})":
    "オントロジーデザイナー: {label}（{id}）",
  "Ontology designer (read-only): {label} ({id})":
    "オントロジーデザイナー（読み取り専用）: {label}（{id}）",
  "Ontology designer: Proposal {id}": "オントロジーデザイナー: 提案 {id}",
  "Ontology designer (read-only): Proposal {id}":
    "オントロジーデザイナー（読み取り専用）: 提案 {id}",
  "This proposal was accepted as v{version}. The draft can't be changed.":
    "この提案は v{version} として承認されました。ドラフトは変更できません。",
  "This draft starts from Latest (v{latest}). Active is v{active}.":
    "このドラフトは「最新」（v{latest}）から始まっています。「アクティブ」は v{active} です。",
  "v{version} was published after this draft started. Update the draft to v{version} to keep your changes on top of it. Accept is off until you update.":
    "このドラフトを始めた後に v{version} が公開されました。ドラフトを v{version} に更新すると、変更がその上に引き継がれます。更新するまで承認はできません。",
  "This draft no longer starts from Latest. Update the draft to keep your changes. Accept is off until you update.":
    "このドラフトは「最新」から始まっていません。変更を引き継ぐには、ドラフトを更新してください。更新するまで承認はできません。",
  // The Inspector and the Chat tab.
  "Inspect the class selected in the graph, its attributes and its relationships.":
    "グラフで選択したクラスと、その属性とリレーションシップを確認できます。",
  "No class selected": "クラスが選択されていません",
  "Select a class in the graph, or find one below, to inspect it.":
    "グラフでクラスを選択するか下で検索すると、内容を確認できます。",
  "Ask questions about the draft or ask for changes. The assistant suggests changes as a change set; nothing changes until you choose Apply.":
    "ドラフトについて質問したり、変更を依頼したりできます。アシスタントは変更を変更セットとして提案します。「適用」を選ぶまで、何も変更されません。",
  "No messages yet. Ask about the draft or ask for a change, for example “Add a parent class Party to Customer.”":
    "まだメッセージはありません。ドラフトについて質問したり、変更を依頼したりできます。例:「Customer に親クラス Party を追加してください。」",
  "No messages were sent on this draft.":
    "このドラフトではメッセージは送信されませんでした。",
  // The Checks tab's sections, by kind of finding.
  "Problems in the draft, what structured queries can't answer, and how the draft differs from the data. Updated after every change.":
    "ドラフトの問題、構造化クエリが回答できない内容、ドラフトとデータとの違いを表示します。変更のたびに更新されます。",
  "Problems in the draft, what structured queries can't answer, and how the draft differs from the data.":
    "ドラフトの問題、構造化クエリが回答できない内容、ドラフトとデータとの違いを表示します。",
  // {findings} is a section's counts by severity, such as "1 warning, 2 info".
  "Unknown domains ({findings})": "不明なドメイン（{findings}）",
  "Unknown ranges ({findings})": "不明な範囲（{findings}）",
  "Classes used as datatypes ({findings})":
    "データ型として使われているクラス（{findings}）",
  "Subclass cycles ({findings})": "サブクラスの循環（{findings}）",
  "Missing labels ({findings})": "ラベルなし（{findings}）",
  "Shared labels ({findings})": "同じラベル（{findings}）",
  "Unconnected classes ({findings})": "つながりのないクラス（{findings}）",
  "Other findings ({findings})": "その他の検出結果（{findings}）",
  "Structured queries ({findings})": "構造化クエリ（{findings}）",
  "Structured queries": "構造化クエリ",
  "What structured queries are": "構造化クエリとは",
  "Structured queries answer questions from the source databases: SPARQL queries through the VKG, and questions in plain language that become SQL. They use only the classes mapped to tables, and the attributes and relationships mapped to columns or joins.":
    "構造化クエリは、ソースデータベースから質問に回答します。VKG を経由する SPARQL クエリと、SQL に変換される自然言語の質問です。使われるのは、テーブルにマッピングされたクラスと、列や結合にマッピングされた属性とリレーションシップだけです。",
  "Compared with the data ({findings})": "データとの比較（{findings}）",
  "Rules ({findings})": "ルール（{findings}）",
  // The Checks tab's Rules section: the Active rules of Governance > Rules that the draft no longer matches.
  "{count} rule names terms this draft removed":
    "{count} 件のルールが、このドラフトで削除された用語を指しています",
  "{count} rules name terms this draft removed":
    "{count} 件のルールが、このドラフトで削除された用語を指しています",
  "{count} rule names terms this draft renamed or merged":
    "{count} 件のルールが、このドラフトで名前が変わったか統合された用語を指しています",
  "{count} rules name terms this draft renamed or merged":
    "{count} 件のルールが、このドラフトで名前が変わったか統合された用語を指しています",
  "{count} rule checks a datatype other than its attribute's range":
    "{count} 件のルールが、属性の範囲とは異なるデータ型を検査しています",
  "{count} rules check a datatype other than their attribute's range":
    "{count} 件のルールが、属性の範囲とは異なるデータ型を検査しています",
  "{old} is now {new}": "{old} は {new} になりました",
  "{attribute} is {range}, the rule checks {datatype}":
    "{attribute} は {range}、ルールが検査するのは {datatype}",
  "The Active rules name only terms this draft keeps, with their datatypes.":
    "アクティブなルールは、このドラフトに残る用語だけを、そのデータ型のまま指しています。",
  "No rule is Active in this namespace.":
    "この名前空間にアクティブなルールはありません。",
  "The rules could not be checked.": "ルールを確認できませんでした。",
  // The name of a line's status icon, which a screen reader reads.
  Success: "成功",
  // The Query and Questions tabs.
  "Test what the draft, the documents and the database can answer before you accept. Queries are read-only, return at most 1,000 rows and must finish within 20 seconds.":
    "承認する前に、ドラフト、ドキュメント、データベースで何に回答できるかをテストできます。クエリは読み取り専用で、返される行は最大 1,000 行です。クエリは 20 秒以内に完了する必要があります。",
  "Test what the documents and the database can answer. Queries are read-only, return at most 1,000 rows and must finish within 20 seconds.":
    "ドキュメントとデータベースで何に回答できるかをテストできます。クエリは読み取り専用で、返される行は最大 1,000 行です。クエリは 20 秒以内に完了する必要があります。",
  "The box already holds the sample.":
    "入力欄にはすでにサンプルが入っています。",
  "Competency questions are what this ontology must be able to answer. Every draft in the namespace shares them.":
    "コンピテンシー質問は、このオントロジーが回答できなければならない質問です。名前空間のすべてのドラフトで共有されます。",
  "Competency questions are what this ontology must be able to answer. Every draft in the namespace shares them. Choose Check to have the assistant test a question against this draft. It reports whether the draft can answer it, can express it but finds no data, or can't express it yet.":
    "コンピテンシー質問は、このオントロジーが回答できなければならない質問です。名前空間のすべてのドラフトで共有されます。「チェック」を選ぶと、アシスタントがこのドラフトで質問をテストし、ドラフトが回答できるか、表現できるがデータがないか、まだ表現できないかを報告します。",
  "Revision {revision} of this draft can answer it: the query returns {count} row.":
    "このドラフトのリビジョン {revision} は回答できます。クエリは {count} 行を返します。",
  "Revision {revision} of this draft can answer it: the query returns {count} rows.":
    "このドラフトのリビジョン {revision} は回答できます。クエリは {count} 行を返します。",
  "Revision {revision} of this draft can express it, but the query finds no data.":
    "このドラフトのリビジョン {revision} は表現できますが、クエリでデータが見つかりません。",
  "Revision {revision} of this draft can't express it yet.":
    "このドラフトのリビジョン {revision} はまだ表現できません。",
  "Revision {revision} of this draft can answer it: the query returns more than {count} rows.":
    "このドラフトのリビジョン {revision} は回答できます。クエリは {count} 行を超える行を返します。",
  // The History tab.
  "Each edit to this draft is saved as a revision, newest first. Accepting the draft publishes its latest revision as a new version.":
    "このドラフトへの編集はそれぞれリビジョンとして保存され、新しい順に表示されます。ドラフトを承認すると、最新のリビジョンが新しいバージョンとして公開されます。",
  "Changes in effect lists the changes the draft still has. All entries also lists undone changes and each undo and redo.":
    "「有効な変更」には、ドラフトに残っている変更が表示されます。「すべての項目」には、元に戻した変更と、元に戻す操作ややり直す操作もそれぞれ表示されます。",
  // The accept dialog.
  "Publish as v{version}": "v{version} として公開",
  "Publish as the next version": "次のバージョンとして公開",
  "Accept and publish": "承認して公開",
  "Accept and publish as v{version}": "承認して v{version} として公開",
  "Another version took the number while this dialog was open: the accept now publishes v{version}. Choose Accept and publish as v{version} to go on.":
    "このダイアログを開いている間に別のバージョンがその番号を使いました。承認すると v{version} が公開されます。続けるには「承認して v{version} として公開」を選んでください。",
  "Draft revision {revision}": "ドラフトのリビジョン {revision}",
  "Accepting publishes v{version}: Latest (v{latest}) plus this proposal's changes. This is true even if an older version is active.":
    "承認すると v{version} が公開されます。内容は「最新」（v{latest}）にこの提案の変更を加えたものです。古いバージョンがアクティブな場合も同じです。",
  "Accepting publishes the next version: Latest (v{latest}) plus this proposal's changes. This is true even if an older version is active.":
    "承認すると次のバージョンが公開されます。内容は「最新」（v{latest}）にこの提案の変更を加えたものです。古いバージョンがアクティブな場合も同じです。",
  "Accepting publishes v{version}: this proposal's changes, with no Latest version to start from.":
    "承認すると v{version} が公開されます。「最新」のバージョンがないため、内容はこの提案の変更だけです。",
  "Accepting publishes the next version: this proposal's changes, with no Latest version to start from.":
    "承認すると次のバージョンが公開されます。「最新」のバージョンがないため、内容はこの提案の変更だけです。",
  "Terms compared with v{version}: {added} added, {changed} changed, {removed} removed.":
    "v{version} と比べた用語: 追加 {added} 件、変更 {changed} 件、削除 {removed} 件。",
  "Terms compared with no version: {added} added, {changed} changed, {removed} removed.":
    "バージョンなしの状態と比べた用語: 追加 {added} 件、変更 {changed} 件、削除 {removed} 件。",
  "{count} of {total} competency question answerable":
    "{total} 件中 {count} 件のコンピテンシー質問に回答可能",
  "{count} of {total} competency questions answerable":
    "{total} 件中 {count} 件のコンピテンシー質問に回答可能",
  "{answer} can answer, {express} can express with no data, {cannot} can't express yet and {unchecked} not checked on this draft.":
    "このドラフトで回答可能 {answer} 件、表現可能（データなし） {express} 件、まだ表現できない {cannot} 件、未チェック {unchecked} 件。",
  // The designer's help.
  "The designer edits this proposal's draft. Accept publishes the draft, exactly as shown, as the next version. With Deploy immediately checked, it also deploys that version.":
    "デザイナーでは、この提案のドラフトを編集します。「承認」を選ぶと、表示されているとおりのドラフトが次のバージョンとして公開されます。「すぐにデプロイ」がオンの場合は、そのバージョンのデプロイも行われます。",
  "After every change, the Checks tab lists the structural problems of the revision on screen, grouped by kind with errors first, what structured queries cannot answer in it, how it compares with the data, and the Active rules it no longer matches. Run full validation validates the draft as Validate does on the proposal page.":
    "「チェック」タブには、変更のたびに、表示中のリビジョンの構造上の問題が種類ごとに（エラーを先頭に）表示され、そのリビジョンで構造化クエリが回答できない内容、データとの比較、そのリビジョンに合わなくなったアクティブなルールも表示されます。「完全な検証を実行」を選ぶと、提案ページの「検証」と同じようにドラフトを検証します。",
  "The Questions tab keeps the competency questions the ontology must answer, shared by every draft of the namespace. Check asks the assistant to test a question against this draft with a query. Follow its work in the Chat tab; the result comes back on the question:":
    "「質問」タブには、オントロジーが回答できなければならないコンピテンシー質問を保存します。質問は名前空間のすべてのドラフトで共有されます。「チェック」を選ぶと、アシスタントがクエリを使って、このドラフトで質問に回答できるかをテストします。作業の様子は「チャット」タブで確認でき、結果は次のように質問に表示されます:",
  "No check has run since the question was written or its text changed.":
    "質問が作成されてから、または質問の文章が変更されてから、まだチェックされていません。",
  "The assistant's query on this draft returns rows.":
    "このドラフトに対するアシスタントのクエリが行を返します。",
  "Not checked on this draft": "このドラフトでは未チェック",
  "The last check ran on another proposal's draft; its result shows in parentheses. Choose Check to test the question against this draft.":
    "最後のチェックは別の提案のドラフトで実行されました。その結果は括弧内に表示されます。このドラフトで質問をテストするには「チェック」を選んでください。",
  "The draft can express the question, but its query returns no rows: a draft holds no data rows. Run on database runs the query on the database's rows.":
    "ドラフトで質問を表現できますが、ドラフトにはデータ行がないため、クエリは行を返しません。「データベースで実行」を選ぶと、データベースの行に対してクエリを実行します。",
  "The draft has no terms to express the question. The assistant also suggests the change set that would add them, which View suggested change opens in the Chat tab.":
    "ドラフトには質問を表現する用語がありません。アシスタントは、それらの用語を追加する変更セットも提案します。「提案された変更を表示」を選ぶと、その変更セットを「チャット」タブで開きます。",
  // The terms of the version lifecycle, used word for word in every help panel.
  "A suggested ontology change from an induction. You review it on its page or in the Ontology designer.":
    "誘導から生まれたオントロジーの変更案です。提案のページまたはオントロジーデザイナーでレビューします。",
  Draft: "ドラフト",
  "Latest with the proposal applied, as you edit it in the designer. Each saved edit is a revision.":
    "「最新」に提案を適用したもので、デザイナーで編集します。編集を保存するたびにリビジョンが 1 つ作られます。",
  "A version created when a proposal is accepted. It is numbered v1, v2 and so on, never changes, and can be deployed.":
    "提案を承認すると作成されるバージョンです。v1、v2 のように番号が付き、変更されることはなく、デプロイできます。",
  Latest: "最新",
  "The newest published version. Every new version starts from it.":
    "公開済みのバージョンのうち最も新しいものです。新しいバージョンはすべてここから始まります。",
  "The one version the namespace serves now. Deploying a version makes it active.":
    "名前空間が現在提供している 1 つのバージョンです。バージョンをデプロイすると、そのバージョンがアクティブになります。",
  // The proposal page's help panel.
  "Proposal help": "提案のヘルプ",
  "Close proposal help": "提案のヘルプを閉じる",
  "Accepted: published as the next version. The namespace serves it once it is deployed.":
    "承認済み: 次のバージョンとして公開されました。デプロイすると名前空間で提供されます。",
  "Accept failed: the accept did not finish. Fix the cause shown on the page, then accept again.":
    "承認に失敗: 承認が完了しませんでした。ページに表示された原因を解決してから、もう一度承認してください。",
  "Open in Ontology designer creates the proposal's draft. From then on you edit the proposal there, and this page shows it before its designer edits.":
    "「オントロジーデザイナーで開く」を選ぶと、提案のドラフトが作成されます。以降は提案をデザイナーで編集し、このページにはデザイナーで編集する前の内容が表示されます。",
  "Continue in Ontology designer goes back to the draft while you can still edit it. Otherwise, View in Ontology designer shows the draft read-only.":
    "ドラフトを編集できる間は、「オントロジーデザイナーで続ける」でドラフトに戻ります。編集できない場合は、「オントロジーデザイナーで表示」でドラフトを読み取り専用で表示します。",
  "Accepting and versions": "承認とバージョン",
  "Accepting publishes the next version: Latest plus this proposal's changes, including any edits made in the Ontology designer. This is true even if an older version is active.":
    "承認すると次のバージョンが公開されます。その内容は、「最新」にこの提案の変更（オントロジーデザイナーでの編集を含む）を加えたものです。古いバージョンがアクティブな場合も同じです。",
  // The proposal page: the designer button and notices, Accept and the Actions menu of an accepted proposal.
  "View in Ontology designer": "オントロジーデザイナーで表示",
  "This proposal is being edited in the Ontology designer. The page below shows it before those edits.":
    "この提案はオントロジーデザイナーで編集中です。以下には、それらの編集を行う前の内容が表示されます。",
  "Published as v{version} from the Ontology designer":
    "オントロジーデザイナーから v{version} として公開済み",
  "View v{version}": "v{version} を表示",
  "This page shows the proposal before its designer edits. The published ontology is v{version}. Open v{version} to see what was published and what changed.":
    "このページには、デザイナーで編集する前の提案が表示されています。公開されたオントロジーは v{version} です。公開された内容と変更点は、v{version} を開いて確認してください。",
  "This proposal was accepted as v{version}.":
    "この提案は v{version} として承認されました。",
  "This proposal was accepted.": "この提案は承認済みです。",
  // The Induction page: Start induction while a proposal awaits review, and the delete warning.
  "Proposal {proposal} is awaiting review. Accept or cancel it before starting a new induction.":
    "提案 {proposal} はレビュー待ちです。新しい誘導を開始する前に、承認するかキャンセルしてください。",
  "It also deletes the proposals tied to it, both those that produced it and any grounded against it, with their Ontology designer drafts. This is generated content and cannot be recovered; re-creating it means re-running induction.":
    "このオントロジーを生成した提案と、このオントロジーに対してグラウンディングされた提案も、オントロジーデザイナーのドラフトとともに削除されます。生成された内容は復元できず、再作成するには誘導を再実行する必要があります。",
  "Deleting the ontology retires all its versions. They stay in the list but can't be deployed. Nothing is served until a new proposal is accepted and deployed. The next proposal you accept starts a new history, numbered on from the newest version. Any other open Ontology designer draft has to be updated before you can accept it.":
    "オントロジーを削除すると、そのすべてのバージョンが廃止されます。廃止されたバージョンは一覧に残りますが、デプロイできません。新しい提案を承認してデプロイするまで、何も提供されません。次に承認する提案から新しい履歴が始まり、バージョン番号は最も新しいバージョンの次から続きます。ほかに開いているオントロジーデザイナーのドラフトは、更新してから承認する必要があります。",
  // ── Governance → Rules ──────────────────────────────────────────────
  "Add rule": "ルールを追加",
  "Add constraint": "制約を追加",
  "CSV columns: name, class_uri, property, description":
    "CSV の列: name、class_uri、property、description",
  "Rules published.": "ルールを公開しました。",
  Disable: "無効化",
  "Disable this rule — it stops being applied the next time you Publish. The rule is kept, so you can approve it again later.":
    "このルールを無効化します — 次回の公開から適用されなくなります。ルールは残るため、後で再び承認できます。",
  "No rule is Active, so publishing removes every rule currently applied to this namespace. You'll be asked to confirm.":
    "有効なルールがないため、公開するとこの名前空間に現在適用されているすべてのルールが削除されます。確認を求められます。",
  "Remove every applied rule?": "適用中のルールをすべて削除しますか？",
  "Publish and remove all": "公開してすべて削除",
  "No rule is Active. Publishing now removes every rule currently applied to this namespace's answers, including rules published before the Rules page existed, until you approve and publish rules again.":
    "有効なルールがありません。今公開すると、ルールページができる前に公開されたルールも含め、この名前空間の回答に現在適用されているすべてのルールが削除されます。再びルールを承認して公開するまで適用されません。",
  "Can't publish — the rules couldn't be loaded, so it isn't known which are Active. Reload the page and try again.":
    "公開できません。ルールを読み込めなかったため、どのルールが有効かわかりません。ページを再読み込みしてもう一度お試しください。",
  "Loading the rules…": "ルールを読み込んでいます…",
  "Approve {name}": "{name} を承認",
  "Reject {name}": "{name} を却下",
  "Disable {name}": "{name} を無効化",
  "Delete {name}": "{name} を削除",
  "No classes were found in the published ontology, so there was nothing to infer rules from. Publish an ontology with classes and properties, or import rules from a file instead.":
    "公開済みのオントロジーにクラスが見つからなかったため、ルールを推論する対象がありませんでした。クラスとプロパティを持つオントロジーを公開するか、代わりにファイルからルールをインポートしてください。",
  "No rules could be inferred from the ontology schema — its properties carry no datatype, cardinality or range information to turn into rules. Author rules directly or import them from a file instead.":
    "オントロジースキーマからルールを推論できませんでした。プロパティにルールに変換できるデータ型、カーディナリティ、範囲の情報がありません。ルールを直接作成するか、ファイルからインポートしてください。",
  "{n} property/properties were skipped — the inference step could not derive a usable rule for them.":
    "{n} 件のプロパティをスキップしました。推論で使用可能なルールを導き出せませんでした。",
  "it defines the named node {node} differently from another Active rule":
    "名前付きノード {node} を別の有効なルールと異なる内容で定義しています",
  "backreferences are not supported": "後方参照はサポートされていません",
  "lookahead and lookbehind are not supported":
    "先読みと後読みはサポートされていません",
  "the pattern is empty": "パターンが空です",
  "the pattern is longer than {n} characters":
    "パターンが {n} 文字を超えています",
  "it is not valid SHACL ({detail})": "有効な SHACL ではありません（{detail}）",
  "it could not be compiled ({detail})":
    "コンパイルできませんでした（{detail}）",
  "it could not be loaded ({detail})": "読み込めませんでした（{detail}）",
  "merged with the other Active rules it is not valid SHACL (for example, it gives a shared named shape a different path)":
    "他の有効なルールと統合すると有効な SHACL になりません（例: 共有の名前付きシェイプに別のパスを指定しています）",
  "Some Active rules were not applied, or are not fully checked:":
    "一部の有効なルールは適用されていないか、完全には確認されていません:",
  "{name}: {reason}": "{name}: {reason}",
  "{name}: {components} not checked on query results":
    "{name}: {components} はクエリ結果では検査されません",
  "it has no runnable definition, so it checks nothing":
    "実行可能な定義がないため、何も検証しません",
  "its pattern cannot be used ({detail})":
    "パターンを使用できません（{detail}）",
  "its definition is no longer allowed ({detail})":
    "定義は現在許可されていません（{detail}）",
  "Class URI": "クラス URI",
  Constraint: "制約",
  "Edit rule": "ルールを編集",
  Imported: "インポート済み",
  "Infer from ontology": "オントロジーから推論",
  "Inference complete — {n} rule(s) added. Review the pending rules below.":
    "推論が完了しました — {n} 件のルールが追加されました。以下の保留中のルールを確認してください。",
  "Inference failed.": "推論に失敗しました。",
  Inferred: "推論済み",
  Manual: "手動",
  Publish: "公開",
  Rule: "ルール",
  "Show fewer": "表示を減らす",
  "Source file": "ソースファイル",
  "The ontology class this check targets.":
    "このチェックが対象とするオントロジークラス。",
  "This rule was auto-inferred. Review and approve it from the Rules list.":
    "このルールは自動推論されました。ルール一覧から確認して承認してください。",
  "Upload a CSV to auto-generate rules. Generated rules are held for review before they take effect.":
    "CSV をアップロードしてルールを自動生成します。生成されたルールは有効になる前にレビュー待ちとして保持されます。",
  // ChatBubble trust-alert / rule explanation copy.
  "Answer contradicts rule findings": "回答がルールの検査結果と矛盾しています",
  "This answer may not be trustworthy":
    "この回答は信頼できない可能性があります",
  "The generated answer indicates approval, but rule validation found blocking violations on the underlying data ({entities}). Treat the stated decision with caution and review the rule findings below.":
    "生成された回答は承認を示していますが、ルール検証で基礎データに重大な違反が見つかりました（{entities}）。示された判断は慎重に扱い、以下のルールの検査結果を確認してください。",
  "The generated answer indicates approval, but rule validation found blocking violations on the underlying data. Treat the stated decision with caution and review the rule findings below.":
    "生成された回答は承認を示していますが、ルール検証で基礎データに重大な違反が見つかりました。示された判断は慎重に扱い、以下のルールの検査結果を確認してください。",
  "Rule explanation": "ルールの説明",
  "Why this result was flagged": "この結果がフラグ付けされた理由",
  "Validation details": "検証の詳細",
  "Technical summary of the rules that flagged this result.":
    "この結果をフラグ付けしたルールの技術的な概要。",
  "Couldn't save this rule. Please try again.":
    "このルールを保存できませんでした。もう一度お試しください。",
  "Couldn't delete this rule. Please try again.":
    "このルールを削除できませんでした。もう一度お試しください。",
  "Couldn't update this rule. Please try again.":
    "このルールを更新できませんでした。もう一度お試しください。",
  "Couldn't publish rules. Please try again.":
    "ルールを公開できませんでした。もう一度お試しください。",
  "Couldn't start inference. Please try again.":
    "推論を開始できませんでした。もう一度お試しください。",
  "A rules file — value rules and cross-field rules in the same file are detected and split automatically.":
    "ルールファイル — 同じファイル内の値ルールとフィールド間ルールは自動的に検出され、分割されます。",
  "A document — rules written in plain language are extracted into draft rules for review.":
    "ドキュメント — 平易な言葉で書かれたルールは、レビュー用のルールの下書きとして抽出されます。",
  "A spreadsheet — one rule per row, with a column for the name, the data it applies to, and a description.":
    "スプレッドシート — 1行につき1つのルール。名前、適用対象のデータ、説明の列があります。",
  "Extracting rules from the file — this can take a moment…":
    "ファイルからルールを抽出しています — しばらくお待ちください…",
  "Imported {n} rule(s) — review them below before publishing.":
    "{n} 件のルールをインポートしました — 公開する前に以下で確認してください。",
  "Import failed. Please try again.":
    "インポートに失敗しました。もう一度お試しください。",
  Close: "閉じる",
  "A rules file, a document, or a spreadsheet.":
    "ルールファイル、ドキュメント、またはスプレッドシート。",
  "Import rules you already have from a file — a rules file, a plain-language document, or a spreadsheet. Unlike Infer, this reads YOUR file, not the ontology. A single file may hold both value rules and cross-field rules; they are split automatically and land as Pending review.":
    "すでにお持ちのルールをファイルからインポートします — ルールファイル、平易な言葉のドキュメント、またはスプレッドシート。Infer とは異なり、これはオントロジーではなくお客様のファイルを読み取ります。1つのファイルに値ルールとフィールド間ルールの両方を含めることができ、それらは自動的に分割され、レビュー保留中として登録されます。",
  "Still working": "処理を継続中",
  "Check again": "再確認",
  "This import is taking longer than expected. It may still be running in the background — check again in a moment, or close this and reopen Import later to see the result.":
    "このインポートは予想より時間がかかっています。バックグラウンドでまだ実行中の可能性があります — しばらくしてから再確認するか、一度閉じて後で再度インポートを開いて結果を確認してください。",
  "This inference is taking longer than expected. It may still be running in the background — check again in a moment, or come back to this page later to see the result.":
    "この推論は予想より時間がかかっています。バックグラウンドでまだ実行中の可能性があります — しばらくしてから再確認するか、後でこのページに戻って結果を確認してください。",
  "Inference complete — no new rules were added.":
    "推論が完了しました — 新しいルールは追加されませんでした。",
  // Governance > Rules — async-job progress/failure Alerts (durability refactor:
  // metric-aligned IN_PROGRESS/COMPLETED/FAILED with processed/total + errors).
  "Extracting rules from the file: {processed}/{total}. This panel will update automatically.":
    "ファイルからルールを抽出しています: {processed}/{total}。このパネルは自動的に更新されます。",
  "Import failed after processing {processed}/{total} rule(s).":
    "{processed}/{total} 件のルールを処理した後にインポートが失敗しました。",
  "Inference in progress": "推論中",
  "Inferring rules from the ontology: {processed}/{total}. This page will update automatically.":
    "オントロジーからルールを推論しています: {processed}/{total}。このページは自動的に更新されます。",
  "Inferring rules from the ontology — this can take a moment. This page will update automatically.":
    "オントロジーからルールを推論しています — しばらくお待ちください。このページは自動的に更新されます。",
  "Inference failed after processing {processed}/{total} candidate(s).":
    "{processed}/{total} 件の候補を処理した後に推論が失敗しました。",
  // Governance > Rules — authoring-time dry-run (validate against sampled data).
  "Validate pending against data": "保留中をデータで検証",
  "Unavailable until this namespace has a published ontology — there is no data graph to validate rules against.":
    "この名前空間にオントロジーが公開されるまで利用できません。ルールを検証するデータグラフがありません。",
  "No rules are pending review. Validate against data checks what a pending rule WOULD flag, so there's nothing to run.":
    "レビュー待ちのルールはありません。データ検証は保留中のルールが何を検出するかを確認するものなので、実行対象がありません。",
  "Dry-run every pending-review rule against a SAMPLE of this namespace's data, without publishing or enabling anything. Shows what each rule would flag so you can review before approving. Non-destructive — no rule is changed.":
    "公開や有効化を行わずに、この名前空間のデータのサンプルに対して、レビュー待ちのすべてのルールをドライランします。各ルールが何を検出するかを表示し、承認前に確認できます。非破壊的で、ルールは変更されません。",
  "Couldn't start validation. Please try again.":
    "検証を開始できませんでした。もう一度お試しください。",
  "This validation is taking longer than expected. It may still be running in the background — check again in a moment, or come back to this page later to see the result.":
    "この検証は予想より時間がかかっています。バックグラウンドでまだ実行中の可能性があります — しばらくしてから再確認するか、後でこのページに戻って結果を確認してください。",
  "Validation failed.": "検証に失敗しました。",
  "Validation against data complete": "データに対する検証が完了しました",
  "No pending rules were validated — there was nothing to run.":
    "検証された保留中のルールはありません — 実行対象がありませんでした。",
  "{n} violation(s) in a sample of {s} instance(s).":
    "{s}件のインスタンスのサンプル中、{n}件の違反。",
  "{n} rule(s) found no violations (validated against a sample — not a full-population guarantee).":
    "{n}件のルールで違反は見つかりませんでした（サンプルに対する検証であり、全体の保証ではありません）。",
  "{n} rule(s) could not be evaluated (no matching data in the sample, or the rule didn't apply to any data in the sample).":
    "{n} 件のルールは評価できませんでした（サンプルに該当するデータがない、またはルールがサンプル内のどのデータにも適用されませんでした）。",
  "{n} rule(s) could not be run — they are unchanged. Try again, or check the rule definition.":
    "{n}件のルールは実行できませんでした — 変更されていません。もう一度試すか、ルール定義を確認してください。",
  "A violation is a record that didn't pass the rule. Before approving, either fix the data or refine the rule so it matches what you mean.":
    "違反とは、ルールに通らなかったレコードのことです。承認する前に、データを修正するか、意図に合うようにルールを調整してください。",
  "Example:": "例：",
  // Governance > Rules — dedicated help side-panel (RulesHelpPanel).
  // Plain-language, jargon-free per the no-jargon UI direction.
  "Rules help": "ルールのヘルプ",
  "Close Rules help": "ルールのヘルプを閉じる",
  "Rules are what this namespace's data must follow. Author or review them here, then Publish to make the active ones take effect when questions are answered.":
    "ルールは、この名前空間のデータが従うべきルールです。ここで作成またはレビューし、公開すると、質問に回答する際に有効なルールが適用されます。",
  "What is a rule?": "ルールとは？",
  "A rule is something your data must follow. When data is answered against, each rule flags the records that don't match — so you catch bad data instead of serving it.":
    "ルールは、データが従うべき条件です。データに対して回答する際、各ルールは一致しないレコードを指摘します。これにより、不正なデータを提供する前に検出できます。",
  "Kinds of rules": "ルールの種類",
  "Value rules look at a single field on a record — for example, an amount must be zero or more, or a status must be one of an allowed set. Cross-field rules compare fields or records — for example, a resolved date must be on or after the date a case was filed. You don't choose a kind up front; it follows from what you describe.":
    "値ルールはレコードの単一フィールドを見ます。例：金額はゼロ以上でなければならない、またはステータスは許可された集合のいずれかでなければならない。フィールド間ルールはフィールドやレコードを比較します。例：解決日は申請日以降でなければならない。種類を事前に選ぶ必要はありません。記述内容から自動的に決まります。",
  "Ways to add rules": "ルールの追加方法",
  "Infer.": "推論。",
  "Let the system suggest rules from your data model, as a starting point when you have none yet.":
    "まだルールがない場合の出発点として、データモデルからルールを提案させます。",
  "Import.": "インポート。",
  "Bring in rules from a file you already have — a rules file, a plain-language document, or a spreadsheet.":
    "すでにお持ちのファイル（ルールファイル、平易な文書、またはスプレッドシート）からルールを取り込みます。",
  "Describe.": "記述。",
  "Write what should be true in plain language and we'll turn it into a rule the system can run.":
    "何が正しくあるべきかを平易な言葉で記述すると、システムが実行できるルールに変換します。",
  "The review lifecycle": "レビューのライフサイクル",
  "New rules start as Pending review. Approve a rule to make it Active. Publish to make the Active rules take effect when questions are answered. Nothing you add is enforced until it is approved and published.":
    "新しいルールは「レビュー待ち」として始まります。ルールを承認すると「有効」になります。公開すると、質問に回答する際に有効なルールが適用されます。追加したものは、承認して公開するまで適用されません。",
  "Trying a rule before you commit": "確定する前にルールを試す",
  "Before approving, you can validate pending rules against a sample of real data. This is non-destructive — nothing is published or enforced — and it shows you which records didn't pass, so you can see what a rule would flag before you commit to it.":
    "承認する前に、保留中のルールを実際のデータのサンプルに対して検証できます。これは非破壊的で、何も公開または適用されません。どのレコードが通らなかったかを表示するため、確定する前にルールが何を指摘するかを確認できます。",
  // Rule validation step, trace groups and skip reasons.
  "{count} row": "{count} 行",
  "{count} rows": "{count} 行",
  "{count} instance": "{count} 件のインスタンス",
  "{count} instances": "{count} 件のインスタンス",
  "{count} conforming row": "適合する {count} 行",
  "{count} conforming rows": "適合する {count} 行",
  "{count} rule warning": "{count} 件のルール警告",
  "{count} rule warnings": "{count} 件のルール警告",
  "{count} value rule": "{count} 件の値ルール",
  "{count} value rules": "{count} 件の値ルール",
  "cross-field rule": "フィールド間ルール",
  "The rules can't be shown because you don't have access.":
    "アクセス権がないため、ルールを表示できません。",
  "Couldn't load the rules. Please try again.":
    "ルールを読み込めませんでした。もう一度お試しください。",
  "You don't have access to manage rules in this namespace.":
    "この名前空間のルールを管理するアクセス権がありません。",
  "Unavailable — this namespace's ontology couldn't be checked.":
    "利用できません。この名前空間のオントロジーを確認できませんでした。",
  "You don't have access to view or manage rules in this namespace. Ask a namespace administrator for access.":
    "この名前空間のルールを表示または管理するアクセス権がありません。名前空間の管理者にアクセスを依頼してください。",
  "cross-field rule {number}": "フィールド間ルール {number}",
  "{count} cross-field rule": "{count} 件のフィールド間ルール",
  "{count} cross-field rules": "{count} 件のフィールド間ルール",
  "{count} issue": "{count} 件の問題",
  "{count} issues": "{count} 件の問題",
  "{count} more rule group": "他 {count} 件のルールグループ",
  "{count} more rule groups": "他 {count} 件のルールグループ",
  "not an allowed value": "許可されていない値",
  "breaks a cross-field rule": "フィールド間ルールに違反",
  "a required value is missing": "必須の値がありません",
  "has more values than allowed": "許可された数より多くの値があります",
  "below the minimum": "最小値を下回っています",
  "above the maximum": "最大値を上回っています",
  "too short": "短すぎます",
  "too long": "長すぎます",
  "not in the required format": "必要な形式ではありません",
  "the wrong type of value": "値の種類が正しくありません",
  "breaks a rule": "ルールに違反",
  "{label}: {count} — {problem}": "{label}: {count} — {problem}",
  "{value} and {cross}": "{value}と{cross}",
  rules: "ルール",
  "no rules are published for this namespace":
    "この名前空間にはルールが公開されていません",
  "no returned column maps to a constrained property":
    "返された列のいずれも、ルールの対象プロパティに対応していません",
  "the returned columns had nothing checkable (e.g. all values were null)":
    "返された列に検証できる値がありませんでした（例：すべての値が null）",
  "there were no rows to check": "検証する行がありませんでした",
  "rule validation is turned off for this environment":
    "この環境ではルール検証が無効になっています",
  "rule validation of the knowledge graph is turned off for this environment":
    "この環境ではナレッジグラフのルール検証が無効になっています",
  "rule validation of deep-reasoning results is turned off for this environment":
    "この環境では深い推論の結果に対するルール検証が無効になっています",
  "answers from the metric engine are not checked against rules yet":
    "メトリクスエンジンからの回答は、まだルールでチェックされません",
  "The rule \u201c{name}\u201d was deleted by someone else, so it couldn't be changed. The list has been refreshed.":
    "ルール「{name}」は他のユーザーによって削除されたため、変更できませんでした。一覧を更新しました。",
  "No rules yet": "ルールはまだありません",
  "A rule is something your data must follow, such as an amount that must be 0 or more. Rules are checked against query answers once you approve and publish them.":
    "ルールは、データが守るべき条件です（例：金額は 0 以上）。ルールは承認して公開すると、クエリの回答に対してチェックされます。",
  "This namespace is archived, so its rules can't be changed.":
    "この名前空間はアーカイブされているため、ルールを変更できません。",
  "Add a rule: describe it in plain language, or write its definition yourself.":
    "ルールを追加します。平易な言葉で説明するか、定義を自分で記述します。",
  "Read-only": "読み取り専用",
  "This file type ({ext}) can't be imported. Use a rules file (.ttl), a spreadsheet (.csv), or a document (.md, .txt or .pdf).":
    "このファイル形式（{ext}）はインポートできません。ルールファイル（.ttl）、スプレッドシート（.csv）、またはドキュメント（.md、.txt、.pdf）を使用してください。",
  "Import failed.": "インポートに失敗しました。",
  "Import rules you already have from a file — a rules file, a plain-language document, or a spreadsheet. Unlike Infer from ontology, this reads your file, not the ontology. A single file may hold both value rules and cross-field rules; they are split automatically and land as Pending review.":
    "すでにお持ちのルールをファイルからインポートします — ルールファイル、平易な言葉のドキュメント、またはスプレッドシート。「オントロジーから推論」とは異なり、これはオントロジーではなくお客様のファイルを読み取ります。1つのファイルに値ルールとフィールド間ルールの両方を含めることができ、それらは自動的に分割され、レビュー保留中として登録されます。",
  "This namespace is archived": "この名前空間はアーカイブされています",
  "Its rules are shown read-only. Adding, importing, editing, deleting, inferring, validating and publishing rules are turned off until the namespace is restored.":
    "ルールは読み取り専用で表示されます。名前空間が復元されるまで、ルールの追加、インポート、編集、削除、推論、検証、公開はできません。",
  "Rules published outside the Rules page are applied":
    "ルールページ以外から公開されたルールが適用されています",
  "This namespace has rules applied that were published another way, for example by accepting an ontology proposal. They are not listed here. Publish from this page to replace them with the Active rules below.":
    "この名前空間には、オントロジー提案の承認など、別の方法で公開されたルールが適用されています。それらはここには表示されません。このページから公開すると、下の有効なルールに置き換わります。",
  "This namespace's ontology was deleted":
    "この名前空間のオントロジーは削除されました",
  "The rules applied to this namespace were removed when its last ontology was deleted. Your rules are kept here; publish an ontology, then Publish to apply them again.":
    "最後のオントロジーが削除されたときに、この名前空間に適用されていたルールは解除されました。ルールはここに保持されています。オントロジーを公開してから「公開」を選択すると、再び適用されます。",
  "Your rules are kept, but they won't be enforced, and \u201cInfer from ontology\u201d is unavailable, until this namespace has a published ontology.":
    "ルールは保持されますが、この名前空間にオントロジーが公開されるまで、ルールは適用されず、「オントロジーから推論」も利用できません。",
  "Added by": "作成元",
  "Response received": "応答を受信しました",
  "Use: {value}": "使用: {value}",
  "This namespace's ontology has no such class, so the rule won't fire and Publish will leave it out. Pick a class from the list.":
    "この名前空間のオントロジーにはこのクラスがないため、ルールは適用されず、公開時にも除外されます。一覧からクラスを選択してください。",
  "This rule was changed by someone else since you opened it. Reload it to see the latest version.":
    "このルールは開いた後に他のユーザーによって変更されました。再読み込みして最新の内容を確認してください。",
  "This rule was changed by someone else since you opened it. The list has been refreshed; review it and try again.":
    "このルールは表示した後に他のユーザーによって変更されました。一覧を更新しました。内容を確認してからもう一度お試しください。",
  "Reload rule": "ルールを再読み込み",
  "This rule was deleted by someone else, so your changes weren't saved. Go back to the Rules list.":
    "このルールは他のユーザーによって削除されたため、変更は保存されませんでした。ルール一覧に戻ってください。",
  "{n} rule(s) repeat an existing rule and were skipped: {names}":
    "{n} 件のルールは既存のルールと重複するためスキップされました: {names}",
  "the ontology has no class {classes}":
    "オントロジーにクラス {classes} がありません",
  Flagged: "検出",
  "Flagged by a rule": "ルールで検出されました",
  "Publishing now would apply no rule: no rule is Active, or every Active rule is left out (for example, each one targets a class the ontology doesn't have). It removes every rule currently applied to this namespace's answers, including rules published before the Rules page existed, until you approve and publish rules again.":
    "今公開すると、適用されるルールがなくなります。有効なルールがないか、有効なルールがすべて除外されます(たとえば、各ルールがオントロジーにないクラスを対象にしている場合)。この名前空間の回答に現在適用されているルール(ルールページができる前に公開されたものを含む)がすべて削除され、ルールを承認して再び公開するまで適用されません。",
  "This rule changed since you opened it.":
    "このルールは、開いた後に変更されました。",
  "More rows were flagged than are marked here.":
    "ここに表示されている以上の行が検出されました。",
  "Drag a file here to upload it, or choose one below.":
    "ここにファイルをドラッグしてアップロードするか、下から選択してください。",
  "the checked columns came back with no values, so the rules could not be checked":
    "チェック対象の列に値がなかったため、ルールをチェックできませんでした",
  "the request ran out of time before the rules could be checked":
    "ルールをチェックする前にリクエストの制限時間がなくなりました",
  "validating this result against the active shape set would exceed the validation work budget (rows were returned unaffected)":
    "この結果を有効なルールで検証すると検証の作業上限を超えるため、検証しませんでした（行はそのまま返されました）",
  "the validator hit an error (rows were returned unaffected)":
    "検証中にエラーが発生しました（行はそのまま返されました）",
  "validation exceeded its time budget (rows were returned unaffected)":
    "検証が制限時間を超えました（行はそのまま返されました）",
  "the validator was at capacity and shed this validation (rows were returned unaffected)":
    "検証の処理能力が上限に達したため、この検証は行われませんでした（行はそのまま返されました）",
  "result set ({rows} rows) exceeds the validation cap ({cap})":
    "結果セット（{rows} 行）が検証の上限（{cap}）を超えています",
  "the result set exceeds the validation row cap":
    "結果セットが検証の行数上限を超えています",
  "validation was skipped": "検証はスキップされました",
  "Rules: validation skipped — {reason}.":
    "ルール：検証はスキップされました — {reason}。",
  "{warnings} across {units} (rows still returned); {rules} checked.":
    "{units}で{warnings}（行はそのまま返されました）。{rules}を検証しました。",
  "{warnings} across {units}; {rules} checked.":
    "{units}で{warnings}。{rules}を検証しました。",
  "{rules} checked across {units} — all passed.":
    "{units}で{rules}を検証しました — すべて合格。",
  "{rules} checked across {units}.": "{units}で{rules}を検証しました。",
  "Rules checked across {units}.": "{units}でルールを検証しました。",
  "{summary} Some rules could not be checked — {reason}.":
    "{summary} 一部のルールは検証できませんでした — {reason}。",
  "the answer was blocked by the content guardrail, so no rules were run":
    "回答はコンテンツガードレールでブロックされたため、ルールは実行されませんでした",
  "{withheld} suppressed — did not satisfy rules (strict mode); {returned} returned.":
    "{withheld}を非表示にしました — ルールを満たしていません（厳格モード）。{returned}を返しました。",
  "Rule warnings (informational — rows were still returned):":
    "ルール警告（情報のみ — 行はそのまま返されました）：",
  "Rule warnings (informational — the answer was still returned):":
    "ルール警告（情報のみ — 回答はそのまま返されました）：",
  "Runtime rule validation did not run for this result.":
    "この結果に対して実行時のルール検証は行われませんでした。",
  "Rule conformance": "ルールの適合状況",
  "Rules: {status}": "ルール：{status}",
  "Rule warnings": "ルール警告",
  "No rule warnings.": "ルール警告はありません。",
  "Namespace instances that did not conform to the published rules. These are informational — the answer was still returned.":
    "公開済みルールに適合しなかった名前空間インスタンス。情報のみ — 回答はそのまま返されました。",
  "Rows that did not conform to the namespace's published rules. These are informational — the rows were still returned in the answer.":
    "名前空間の公開済みルールに適合しなかった行。情報のみ — 行は回答にそのまま含まれています。",
  "No rule violations were found in the validated columns. Coverage is limited to the columns listed below.":
    "検証された列にルール違反は見つかりませんでした。対象範囲は下に示す列に限られます。",
  "Skipped — {reason}.": "スキップ — {reason}。",
  "Rules that some namespace instances did not satisfy. Informational — the answer was still returned.":
    "一部の名前空間インスタンスが満たさなかったルール。情報のみ — 回答はそのまま返されました。",
  "Rules that some returned rows did not satisfy. Informational — the rows were still returned in the answer.":
    "返された一部の行が満たさなかったルール。情報のみ — 行は回答にそのまま含まれています。",
  "{issues} · {rules} checked · {duration} ms":
    "{issues} · {rules}を検証 · {duration} ms",
  "{warnings} across {units}.": "{units}で{warnings}。",
  "{warnings} across {units} (rows still returned).":
    "{units}で{warnings}（行はそのまま返されました）。",
  "Rules checked across {units} — all passed.":
    "{units}でルールを検証しました — すべて合格。",
  "The rules checked on this result.": "この結果で検証されたルールです。",
  "Rules checked:": "検証されたルール:",
  "Rules checked (+{count} more):": "検証されたルール（ほか{count}件）:",
  "{name} — passed": "{name} — 合格",
  "{name} — not checked (a column it reads was not returned)":
    "{name} — 未検証（読み取る列が返されませんでした）",
  "{name} — {count} flagged": "{name} — {count}が違反",
  "{name} — flagged": "{name} — 違反",
  "Some rules could not be evaluated — the namespace has no sampled data for their target class yet.":
    "一部のルールは評価できませんでした — この名前空間には、対象クラスのサンプルデータがまだありません。",
  "No pending rules to validate in this namespace.":
    "この名前空間には検証するレビュー待ちのルールがありません。",
  "No rules were found in the uploaded file.":
    "アップロードしたファイルにルールが見つかりませんでした。",
  "No text could be read from this document. A scanned PDF has no text layer; export it with text, or paste the text into a .txt or .md file.":
    "このドキュメントからテキストを読み取れませんでした。スキャンした PDF にはテキストレイヤーがありません。テキスト付きで書き出すか、テキストを .txt または .md ファイルに貼り付けてください。",
  "The document is {length} characters long. Only the first {limit} were read, so rules stated after that point were not imported.":
    "このドキュメントは {length} 文字あります。最初の {limit} 文字だけを読み取ったため、それ以降に書かれたルールはインポートされませんでした。",
  "{n} rule(s) already present were skipped (unchanged).":
    "既に存在する {n} 件のルールはスキップしました（変更なし）。",
  "{n} rule(s) matched an existing name but changed — added as new Pending review so you can supersede the current one.":
    "{n} 件のルールは既存の名前と一致しましたが内容が変更されていたため、現在のルールを置き換えられるよう新しい「レビュー待ち」として追加しました。",
  "Some rules have no runnable definition yet — add their rule logic to validate them.":
    "一部のルールには、まだ実行できる定義がありません — 検証するにはルールのロジックを追加してください。",
  "{n} rule(s) have no runnable definition yet — add the rule logic to validate them.":
    "{n} 件のルールには、まだ実行できる定義がありません — 検証するにはルールのロジックを追加してください。",
  "Ontology-guided extraction (optional)":
    "オントロジーによる抽出ガイド（任意）",
  "Select an ontology already registered in this namespace to guide BOTH the entity classes and the topics below. Its classes and relationships steer (align) or constrain (strict) what the extractor emits.":
    "この名前空間に登録済みのオントロジーを選択すると、下のエンティティクラスとトピックの両方をガイドします。そのクラスと関係が、抽出器の出力を導く（align）または制約し（strict）ます。",
  "Select a namespace ontology": "名前空間のオントロジーを選択",
  "Namespace ontology": "名前空間のオントロジー",
  "Choose an ontology already registered in this namespace. It is downloaded and stored with this source.":
    "この名前空間に登録済みのオントロジーを選択します。ダウンロードされ、このソースとともに保存されます。",
  "Choose an ontology": "オントロジーを選択",
  "Could not load namespace ontologies.":
    "名前空間のオントロジーを読み込めませんでした。",
  "Uploading…": "アップロード中…",
  "Uploaded.": "アップロードしました。",
  "Select a namespace ontology, or choose None.":
    "名前空間のオントロジーを選択してください。または「なし」を選択してください。",
  Align: "整合（align）",
  "Adopt the ontology's names for terms it declares; keep facts it does not cover.":
    "オントロジーが宣言する用語にはその名前を採用し、カバーしていない事実はそのまま保持します。",
  Strict: "厳格（strict）",
  "Also drop facts that do not conform to the ontology.":
    "さらに、オントロジーに適合しない事実を除外します。",
  "The ontology guides both the entity classes and the topics below.":
    "オントロジーは、下のエンティティクラスとトピックの両方をガイドします。",
  "The content filter blocked this message or the terms sent with it, so the assistant did not answer. Change the message or the selected terms and send it again.":
    "コンテンツフィルターがこのメッセージまたは一緒に送信した用語をブロックしたため、アシスタントは回答しませんでした。メッセージまたは選択した用語を変更して、もう一度送信してください。",
  "The content filter blocked this competency question, so the assistant did not check it. Change the question and choose Check again.":
    "コンテンツフィルターがこのコンピテンシー質問をブロックしたため、アシスタントはチェックしませんでした。質問を変更して、もう一度「チェック」を選んでください。",
  "The assistant reached its tool or time budget for this message.":
    "アシスタントは、このメッセージに使えるツール呼び出しまたは時間の上限に達しました。",
  "The assistant could not finish this message. Try again.":
    "アシスタントはこのメッセージの処理を完了できませんでした。もう一度お試しください。",
  "The assistant stopped unexpectedly. Send your message again.":
    "アシスタントが予期せず停止しました。メッセージをもう一度送信してください。",
  "This draft was accepted first in another tab or by someone else, so this accept did not run. The page shows that accept's result when it ends.":
    "このドラフトは別のタブまたは別のユーザーが先に承認したため、この承認は実行されませんでした。その承認が終わると、結果がこのページに表示されます。",
  "A run counts every table it induces that matched no grounding target, also one the latest version already has. The accept dialog lists what accepting adds to Latest.":
    "誘導の実行では、誘導したテーブルのうちグラウンディング対象に一致しなかったものをすべて数えます。「最新」のバージョンにすでにあるテーブルも含まれます。承認によって「最新」に追加されるものは、承認のダイアログに一覧表示されます。",
  "If a version maps tables or columns that are not in the approved source catalog, the deploy dialog lists them, and you have to confirm that queries reading them will fail before you can deploy. While the active version maps any, the Versions tab and the version's page warn about them.":
    "承認済みのソースカタログにないテーブルや列をバージョンがマッピングしている場合は、デプロイのダイアログにそれらが表示されます。それらを読み取るクエリが失敗することを確認するまで、デプロイできません。アクティブなバージョンがそれらをマッピングしている間は、「バージョン」タブとそのバージョンのページに警告が表示されます。",
  "{version}, the active version, maps tables that are not in the approved source catalog":
    "アクティブなバージョン {version} は、承認済みのソースカタログにないテーブルをマッピングしています",
  "{version}, the active version, maps columns that are not in the approved source catalog":
    "アクティブなバージョン {version} は、承認済みのソースカタログにない列をマッピングしています",
  "Queries that read {columns} fail. Approve the source's re-scan, or re-induce the source and accept its proposal and deploy the new version, or roll back to a version that does not map them.":
    "{columns} を読み取るクエリは失敗します。データソースの再スキャンを承認するか、データソースを誘導し直してその提案を承認し、新しいバージョンをデプロイするか、これらをマッピングしていないバージョンにロールバックしてください。",
  "The ontology accepted before versions (recorded as v1 by the next accept)":
    "バージョン導入前に承認されたオントロジー（次の承認で v1 として記録されます）",
  "No versions yet. This namespace serves an ontology accepted before versions. The next accept, or opening a proposal in the Ontology designer, records it as v1.":
    "バージョンはまだありません。この名前空間は、バージョン導入前に承認されたオントロジーを提供しています。次に承認するか、オントロジーデザイナーで提案を開くと、そのオントロジーが v1 として記録されます。",
  "{count} mapped table is not in the approved source catalog":
    "マッピングされたテーブル {count} 件が承認済みのソースカタログにありません",
  "{count} mapped tables are not in the approved source catalog":
    "マッピングされたテーブル {count} 件が承認済みのソースカタログにありません",
  "{count} mapped column is not in the approved source catalog":
    "マッピングされた列 {count} 件が承認済みのソースカタログにありません",
  "{count} mapped columns are not in the approved source catalog":
    "マッピングされた列 {count} 件が承認済みのソースカタログにありません",
  "Queries that read them fail once v{version} is active. A source that waits for its re-scan review reads as missing until it is approved again.":
    "v{version} がアクティブになると、これらを読み取るクエリは失敗します。再スキャンのレビュー待ちのデータソースは、再び承認されるまでカタログにないものとして扱われます。",
  "I understand that queries reading these tables will fail":
    "これらのテーブルを読み取るクエリが失敗することを理解しました",
  "I understand that queries reading these columns will fail":
    "これらの列を読み取るクエリが失敗することを理解しました",
  "The source catalog could not be checked.":
    "ソースカタログを確認できませんでした。",
  "Acknowledge the queries that will fail first.":
    "先に、失敗するクエリを確認してください。",
  "Columns not in the source catalog: {columns}":
    "ソースカタログにない列: {columns}",
  "Every mapped table and column is in the source catalog.":
    "マッピングされたテーブルと列はすべてソースカタログにあります。",
  "a column the query reads is not in the source":
    "クエリが読み取る列がソースにありません",
  // Tier-2 drop visibility: a result found but not used, and one kept as a fallback.
  "Tier 2 result not used (low confidence)":
    "Tier 2 の結果は不使用（信頼度が低い）",
  "NL→SQL result kept as fallback": "NL→SQL の結果をフォールバックとして保持",
  "VKG result kept as fallback": "VKG の結果をフォールバックとして保持",
  "NL→SPARQL result kept as fallback":
    "NL→SPARQL の結果をフォールバックとして保持",
  Deferred: "保留",
  "A Tier 2 result was not used because its confidence was low.":
    "信頼度が低いため、Tier 2 の結果は使用されませんでした。",
  "Tier 2 result not used: {rows} at confidence {confidence}, below the {threshold} threshold":
    "Tier 2 の結果は不使用: {rows}、信頼度 {confidence}（しきい値 {threshold} 未満）",
  "Tier 2 result not used: {rows} (capped) at confidence {confidence}, below the {threshold} threshold":
    "Tier 2 の結果は不使用: {rows}（上限で打ち切り）、信頼度 {confidence}（しきい値 {threshold} 未満）",
} as const;
