# Azure SQL メンテナンス

Windows x64 用のデスクトップアプリです。GitHub の Releases から `SqlFleet.exe` をダウンロードして起動します。ソースからビルドすると `dist\SqlFleet.exe` が生成されます。

初期画面はローカルデモです。1,032 件の DB と 1 件のプールがあり、テナント DB は `t0001_aonagi_logistics`、`t0002_tsukishiro_foods` のような架空の企業名で表示します。1,031 件のテナント DB に `Role=ClientDB` タグがあります。旧名で保存したデモ計画の履歴は閲覧できます。続きの実行には現在の DB 名で計画を作成してください。

## 最初の操作

1. **リソース台帳**の左側で論理サーバー・検索・種別・タグ（例 `Role=ClientDB`）で候補を絞り込みます。列見出しで並べ替え、Ctrl・Shift または「表示中を全選択」で行を選び、「対象に追加 →」で右側の「選択済み」に移します。フィルターを切り替えて別のサーバーからも追加できます。計画の対象は右側の全件です。右側で行を選んで「← 対象から外す」と候補に戻ります。
2. **負荷グラフ**は候補を1件選んで開きます。右側の「選択済み」でも行をダブルクリックして開けます。プール所属 DB の容量欄は「プール共有」と表示します。グラフ上部で DB とプールを切り替えて CPU、データ I/O、ログ I/O の区間最大値を確認できます。
3. **計画を作成**で先行実行する DB と操作を選択します。SQL は直接入力するか UTF-8 のファイルを開きます。SQL・DDL・インデックス保守の各 DB について、任意の事前条件 SELECT が数値 1 を 1 行 1 列で返すことを確認できます。
4. **計画を保存して確認**で SQL、全対象、順番、接続先を確認します。**操作内容**タブの**内容を確認して実行**を押し、確認画面で承認すると先行 1 件が始まります。実行できない場合は画面下部に理由が表示されます。
5. **実行結果**で先行 DB の値とアプリケーションの挙動を確認し、次のバッチを承認します。新規計画の初期値は 1 バッチ 20 件、最大 4 DB 同時です。「バッチ件数」と「最大同時 DB 数」はどちらも 1～128 件に設定できます。別々のプール・単体 DB を並行して処理し、同じプールは 1 件ずつ処理します。各 DB の結果は計画順に比較し、CSV と JSONL で保存できます。
6. 実行中は画面上部に経過時間、計画全体の完了・実行中・未開始の件数が表示されます。**未開始分を停止**は新しい対象への着手を止めます。**実行中のSQLも中断**は未開始分を止め、この計画の実行中の SQL・インデックス保守にも中断を要求します。コミット済みの変更は残ります。リソース調整は Azure に送信した操作の完了を待ちます。台帳・負荷グラフの**取得を中止**は応答待ちの終了後に結果を破棄します。

CLI では計画作成時に `--batch 20 --parallel 4` のように指定します。バッチ件数は 1 回に承認する上限、並列数は同時に処理する DB の上限です。並列数を含まない旧版の計画は従来どおり 1 件ずつ実行されます。リソース調整は 1 計画 1 リソースです。

先行実行後の承認範囲に 10 プールそれぞれの対象 DB と単体 DB 100 件があれば、最大 110 件が独立して実行できます。バッチ件数が 20 件なら最大同時 DB 数を 110 にしても一度に動くのは 20 件までです。並列数が大きいほど、停止時に開始済みの対象も多くなり得ます。また、メトリックスの一斉取得は Azure 管理 API のスロットリングの対象です。[Azure Resource Manager の要求制限](https://learn.microsoft.com/en-us/azure/azure-resource-manager/management/request-limits-and-throttling)

デモの SQL エンジンは SQLite です。`orders(id, amount)` と `ix_orders_amount` を利用できます。デモ用の SELECT、DDL と REINDEX は対象ごとのローカル DB に実行されます。負荷値とスケーリングは模擬データです。T-SQL、ロック、フェイルオーバー、Azure の遅延は検証用 Azure SQL Database で確認してください。

## Azure への接続

Azure Public Cloud に対応しています。GUI はログイン情報からテナント ID と有効なサブスクリプションを取得します。接続先が 1 件なら台帳を開き、複数ならサブスクリプション名・アカウント・ID の一覧から選択します。選択した 1 サブスクリプションの論理サーバー、プール、ユーザー DB を取得します。

- **Azure にログイン**は端末の Azure CLI を使います。アプリ登録や ID 入力は不要です。**接続先を変更 → Azure にログイン**でアカウントを選びます。すでに端末で `az login` 済みなら、**Azure CLI のログインを使用**で既存の接続先を取得できます。[Windows 版 Azure CLI](https://learn.microsoft.com/ja-jp/cli/azure/install-azure-cli-windows)
- **登録済みアプリでサインイン**は組織のデスクトップ用アプリのクライアント ID を使用します。ログインしたディレクトリのサブスクリプションを自動取得します。シングルテナントのアプリやゲストとして別のディレクトリに接続する場合はテナント ID を指定できます。モバイル・デスクトップ用リダイレクト URI は `http://localhost:8400`、委任された API アクセスは Azure Service Management と Azure SQL Database の `user_impersonation` を構成してください。トークンはプロセス内に保持します。[Microsoft の対話型認証の仕様](https://learn.microsoft.com/en-us/python/api/azure-identity/azure.identity.interactivebrowsercredential?view=azure-python)
- **台帳・監視**には対象リソースの読み取りと `Microsoft.Insights/metrics/read` が必要です。**リソース調整**には対象 DB またはプールの write 権限が必要です。Azure RBAC と各 DB 内の SQL 権限は個別に設定します。
- **SQL 接続**には端末で利用できる x64 版 Microsoft ODBC Driver 18 for SQL Server、Azure SQL の Entra 認証設定、対象 DB のユーザーと SQL 権限が必要です。利用する操作ごとに SELECT、DDL、インデックス操作、診断 DMV の権限を割り当ててください。端末から SQL エンドポイントに接続できるネットワーク・DNS が必要です。TLS の証明書を検証します。[ODBC Driver の配布元](https://learn.microsoft.com/en-us/sql/connect/odbc/download-odbc-driver-for-sql-server) / [Entra アクセストークンと ODBC](https://learn.microsoft.com/en-us/sql/connect/odbc/using-azure-active-directory?view=sql-server-ver17)

## 操作ごとの動作

| 操作 | 実行内容と確認点 |
| --- | --- |
| SQL・DDL | 対象 DB ごとに接続を開き、事前条件と信頼できる T-SQL の 1 バッチを実行します。通常のトランザクション対応 SQL は DB 単位でコミットします。自己コミット、外部副作用、別トランザクションを開くストアドプロシージャはこの保護の外です。対象全体をまたぐロールバックはありません。参照運用は読み取り専用の DB 権限で行ってください。 |
| インデックス保守 | 先行 DB のカタログからスキーマ・テーブル・インデックスを選びます。対象は有効なディスクベースの行ストアインデックスです。保守を計画する際は「再編成」か「再構築」を選択します。各 DB の実行前に同じ名前の対象が存在することを確認し、再編成ではページロックの許可も確認します。 |
| リソース調整 | 単体 DB またはプール 1 件について、現在の tier・family の範囲で SKU 名と容量を指定します。リージョン・SKU で利用可能な有効な組み合わせを選択してください。プール所属 DB はプールを選択して調整します。計画に所属全 DB を記録し、実行直前に所属の変化を確認します。Azure の受理後は操作を追跡し、SKU と稼働状態を照合します。価格や接続に影響する操作です。[DB 更新](https://learn.microsoft.com/en-us/rest/api/sql/databases/update?view=rest-sql-2023-08-01) / [プール更新](https://learn.microsoft.com/en-us/rest/api/sql/elastic-pools/update?view=rest-sql-2023-08-01) |
| 負荷による停止 | SQL とインデックス保守の直前に、DB と所属プールの直近 5 分以内の CPU・データ I/O・ログ I/O の最大値を検査します。いずれかの指標に新しい値がない場合、または上限以上の場合は対象に着手しません。既定上限は 80% です。計測には遅延があり、処理中の急変は実行前の検査対象外です。[Azure SQL のメトリックス](https://learn.microsoft.com/en-us/azure/azure-sql/database/monitoring-sql-database-azure-monitor-reference?view=azuresql) |

### インデックスを診断して操作を選ぶ

「インデックス保守」で候補を選ぶと「選択した1件を診断…」が使えます。確認画面にサーバー・DB・インデックス名と負荷を表示し、同意した場合だけ診断 SQL を実行します。診断範囲は先行 DB の選択インデックスの全パーティションです。SAMPLED モードでも小さいインデックスは全ページを読み取る場合があります。ほかの DB を診断するには先行 DB を切り替えます。

結果画面には断片化率・ページ密度・ページ数・フィルファクター・使用統計の累積スキャン数と判断理由が表示されます。判定はこのツールの目安です。例えば 1,000 ページ未満なら見送り、計測値やスキャン実績が不足していれば判断保留とします。スキャン実績があり、断片化率が 30% 以上で、ページ密度がフィルファクター（0 は 100% として比較）を 15 ポイント以上下回る場合は再構築の検討を促します。実施前には対象 DB のクエリ時間や I/O の傾向も確認してください。[Microsoft のインデックス保守指針](https://learn.microsoft.com/en-us/sql/relational-databases/indexes/reorganize-and-rebuild-indexes)

- **見送り（診断のみ）** が初期値です。結果を見てそのまま閉じることができます。
- **再編成（REORGANIZE）** はオンラインでリーフページを整理します。統計は自動更新されず、中断時には完了した部分が残ることがあります。
- **再構築（REBUILD）** はインデックスを作り直します。このツールでは ONLINE、MAXDOP 1、低優先ロック待ちを指定します。

選んだ保守方法は計画内の全対象 DB に適用されます。先行 DB の診断から他の DB の状態を推定したり、操作を自動承認したりする機能はありません。デモの診断値と再編成の実行結果は模擬データです。CLI では `plan index --index-method reorganize` または `--index-method rebuild` で指定でき、省略時は従来どおり再構築です。

### スキーマ差異を検知する例

ClientDB に列を追加する場合は、先に各 DB で事前条件を確認できます。次の例は対象テーブルが存在し、列がまだ存在しない場合に通過します。対象に合わせて名前と条件を変更してください。

```sql
SELECT CASE WHEN OBJECT_ID(N'dbo.Orders', N'U') IS NOT NULL
              AND COL_LENGTH(N'dbo.Orders', N'ExportedAt') IS NULL
            THEN 1 ELSE 0 END;
```

## 中断と結果の扱い

- 実行前に計画のハッシュ、期限、リソース ID、DB 固有 ID、タグ、所属、SKU と状態を照合します。先行またはバッチ単位で承認範囲を固定します。書き込み要求の自動再送は行いません。
- **計画と実行結果**で「結果の確認が必要」と表示された計画を開くと、**対象ごとの状態**に該当行が表示されます。これは、タイムアウトや端末終了などで完了を確認できなかった対象です。例えば列追加の直後に通信が切れた場合は、対象DBで列名・型を確認します。**確認結果を記録**で反映状況を選び、根拠を入力して保存します。保存は端末の履歴を更新し、この計画を終了します。SQLの再実行や取り消しは行いません。不明な場合は閉じて後から確認できます。残作業は必要な対象だけで新しい計画を作成してください。
- 計画・実行意図・結果・監査履歴は `%LOCALAPPDATA%\SqlFleet` の SQLite に保存します。排他制御は同じ作業領域を使うプロセス間で有効です。複数端末や別の Windows ユーザーの同時操作は統制されません。監査には端末ユーザーを、ブラウザー認証時の承認には Entra ユーザー名も記録します。これは端末内の履歴であり、組織横断の改ざん防止監査には Azure 側の監査も使用してください。
- SQL 本文、結果、エラー、エクスポートには顧客データが含まれる場合があります。端末のアクセス権・暗号化・保管期間を運用に合わせて管理してください。結果は 1 セット 1,000 行、1 DB 合計約 2 MB の行データまでを保存し、打ち切りを表示します。集約には COUNT、SUM 等を SQL 内で指定すると端末への転送を抑えられます。
- CSV は対象リソース ID、状態、結果セット、行番号、列名配列、値配列、打ち切り有無、詳細を保存します。JSONL は 1 リソース 1 行です。既存ファイルは上書きしません。

## ソースからの起動・検証

Windows と Python 3.13 x64 で検証しています。

```powershell
python -m venv .venv
.\.venv\Scripts\python.exe -m pip install -r requirements.txt
.\.venv\Scripts\python.exe desktop.py
.\.venv\Scripts\python.exe -m unittest -v
```

実行ファイルを再ビルドする場合は、仮想環境に PyInstaller をインストールして次のコマンドを実行します。

```powershell
.\.venv\Scripts\python.exe -m PyInstaller --onefile --windowed --name SqlFleet --icon assets/sqlfleet.ico --add-data "assets/sqlfleet.ico:assets" --manifest SqlFleet.manifest --copy-metadata azure-identity --collect-data msal desktop.py
```

CLI は GUI と同じ計画・実行エンジンを使用します。`python fleet.py --help` でサブコマンドを確認できます。検証では `python fleet.py --state .\demo-state inventory --tag Role=ClientDB` のように作業領域を分けられます。
