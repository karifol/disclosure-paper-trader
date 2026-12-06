# disclosure-paper-trader

LLM（Claude）が日本株の決算短信・業績修正を読んで判断し、実際のお金を使わずに
翌営業日の寄付きで仮想売買するペーパートレード環境です。判断はすべて改ざんできない
台帳に記録し、「その時点で手に入った情報だけで判断した」ことを後から証明できるようにします。

## 1日の流れ（日本時間）

| 時刻 | コマンド | 内容 |
| --- | --- | --- |
| 5分ごと | `dpt tick`（PC 版）/ `dpt poll`（AWS 版） | J-Quants の TDnet アドオンから新着開示を取得し、対象の開示を Claude が判断 |
| 8:00 | `dpt orders` | 前日 8:00〜当日 8:00 の判断を、当日の寄付成行注文にする |
| 18:30 | `dpt eod` | 当日の始値で約定、株式分割の反映、評価額の記録、ダッシュボード更新 |
| 23:15 | `deploy/backup.sh` | SQLite・PDF・ダッシュボードを S3 へ、台帳の最終ハッシュを記録 |

### 約定ルール
- 寄付成行は当日の始値で約定。始値がストップ高（買い）・ストップ安（売り）なら**未約定**。
- 1銘柄の金額は「評価額 × 10% × 確信度」、株数は前日出来高の 1% まで、100株単位。
- 保有は判断が示した営業日数（1〜20）で手仕舞い。悪い開示が出たら前倒しで売る。
- 手数料は既定 0 円（`DPT_COMMISSION_YEN`）。

### 対象
- 市場: プライム（`DPT_MARKET`）
- 開示: タイトルが「決算短信」または「業績予想…修正」（`DPT_TITLE_PATTERN`）。訂正は除外。

### LLM の費用
- Anthropic API を直接使用（既定 `claude-opus-5-5`、effort `medium`）。Max プランの月 100 ドルの API クレジットで賄う前提。
- 判断ごとの推定費用を台帳に残し、月の累計が `DPT_MONTHLY_BUDGET_USD`（既定 95 ドル）に達したら、その月の残りは判断しない（`processed=-2` で記録）。
- 予算内で多く処理できるよう、前日の売買代金が大きい銘柄から先に判断する。

### 改ざん防止
判断・注文・約定は `ledger` テーブルに追記のみで記録し、各行が前の行のハッシュを含みます。
`dpt verify` で検証、`dpt head` で最終ハッシュを出力します。毎晩のハッシュを Git などに残しておけば、
後から判断を書き換えていないことを示せます。

## まずは自分の PC で動かす（検証版）

いまは AWS を保留にし、Windows PC 上で Claude Code のヘッドレス実行（`claude -p`）を使って判断します。
Claude のプラン（Max）にログインした Claude Code を使うので、API キーは不要です。PC が起きている間だけ動きます。

### 仕組み
- タスクスケジューラが 5 分ごとと、ログオン時に `dpt tick` を 1 回実行します（`local/windows/register-task.ps1`）。
- `dpt tick` は「いまやるべきこと」を全部やり、PC が止まっていた分も追いつきます。
  - 前回から今日までの開示を取得（最大 7 日さかのぼる）
  - 未判断の開示を Claude に判断させる
  - 8:00〜9:00 の間なら当日の寄付注文を確定
  - 終わった営業日の約定・評価を、日足が出ている日まで順に処理
- 判断は `claude -p` を空の作業フォルダで実行し、使えるツールは Read（開示 PDF）・WebSearch・WebFetch だけです。
  判断時刻より前の報道や市場予想を検索させ、使った記事の URL と公開日時を `sources` として台帳に残します。

### 取りこぼしの扱い
| 状況 | 扱い |
| --- | --- |
| 開示を、その開示が対象の注文締切（翌営業日 8:00）より前に見つけた | 通常どおり判断 |
| 締切を過ぎてから見つけた（PC が止まっていた） | **判断しない**（`processed=-3`）。後から検索すると株価の反応を知ってしまうため |
| 9:00 までに注文確定できなかった日 | その日の注文はなし（台帳に `missed_session`）。翌日以降に持ち越さない |
| 約定・評価 | 後からでも日足で正しく計算できるので、起動時にまとめて処理 |
| プランの使用上限に達した | その回の判断を止め、次の tick で再開。締切を過ぎたものは上の「判断しない」になる |

### セットアップ（Windows）
1. Python 3.11 以上と Claude Code（ネイティブ版）を入れ、`claude` で一度ログインしておく。
2. PowerShell で:
   ```powershell
   git clone https://github.com/karifol/disclosure-paper-trader
   cd disclosure-paper-trader
   py -m venv .venv; .venv\Scripts\pip install -e .
   copy local\env.example local\env   # J-Quants のキーを書く。試すだけなら DPT_AGENT=stub
   powershell -ExecutionPolicy Bypass -File local\windows\register-task.ps1
   ```
3. ログは `data\logs\tick-YYYY-MM.log`、ダッシュボードは `data\report\index.html`。

Mac に移すときは同じ `dpt tick` を launchd から 5 分ごとに呼べば動きます。AWS に移すときも同じです。

### プランで動かすときの注意
- Claude Code のヘッドレス実行はプランの使用量（5 時間ごと・週ごとの上限、チャットと共有）から消費します。
  使用量は Claude Code で `/usage` か `/status` で確認できます。
- Max に付く月額の API クレジットは、Console の API キーで `claude -p` を動かしたときに使われる別枠です。
  プランのログインで動かす場合は使われません。
- 規約上、プランの利用上限は「通常の個人利用」を前提にしています。自分の検証用に自分の PC で回す範囲にとどめ、
  他人に提供するサービスにする場合は API キーに切り替えます。
- 判断 1 件あたりの API 換算額（`api_equiv_usd`）を台帳に残すので、AWS + API キーに移すときの費用見積もりに使えます。

## 将来: ニュース起点の判断（ステップ 2）
開示だけでなく、ニュースをきっかけに判断する流れを後から追加します。保有銘柄と監視銘柄のニュースを定期的に検索し、
材料になりそうなものだけ判断させる想定です。詳細は設計ドキュメントを参照。

## AWS（Lightsail）への構築（保留中）

> いまは上の PC 版で検証中です。費用の見通しが立ったらこちらに移します。

AWS のリソースは [AWS SAM](https://docs.aws.amazon.com/serverless-application-model/) のテンプレート
`infra/template.yaml` で管理します。作られるのは次のとおりです。

| リソース | 内容 |
| --- | --- |
| Lightsail インスタンス | 東京、Ubuntu 24.04、1GB プラン。SSH（22）だけ開放。毎日自動スナップショット |
| Lightsail 静的 IP | 再起動しても変わらない SSH 先 |
| S3 バケット | 毎晩のバックアップとダッシュボード。非公開・暗号化・バージョニング有効。スタックを消しても残る |
| IAM ユーザーとアクセスキー | 上の S3 バケットだけ読み書きできる。Lightsail は IAM ロールを使えないため |
| Secrets Manager | 上のアクセスキーを保管（月 0.4 ドル程度） |

### 構成図

```mermaid
flowchart LR
  subgraph AWS["AWS 東京リージョン（infra/template.yaml を SAM でデプロイ）"]
    LS["Lightsail インスタンス 1GB<br/>cron: 5分ごと 開示取得→Claude判断<br/>8:00 注文確定 / 18:30 約定・評価<br/>SQLite 台帳・PDF<br/>静的IP・毎日自動スナップショット"]
    S3[("S3 バケット<br/>非公開・暗号化・バージョニング<br/>バックアップ / ダッシュボード")]
    IAM["IAM ユーザー<br/>S3 だけ読み書き可"]
    SM["Secrets Manager<br/>IAM ユーザーのアクセスキー"]
    LS -- "毎晩バックアップ" --> S3
    IAM -. "権限" .-> S3
    SM -. "キーを保管" .-> IAM
  end
  JQ["J-Quants API<br/>TDnet 開示・株価・財務"]
  AN["Anthropic API<br/>Claude Opus 5.5"]
  GH["GitHub<br/>コード・台帳ハッシュ"]
  YOU["あなたの PC<br/>sam deploy / SSH / ブラウザ"]
  LS --> JQ
  LS --> AN
  LS --> GH
  YOU -- "SSH" --> LS
  YOU -- "presigned URL で閲覧" --> S3
  YOU -- "print-env.sh" --> SM
```

### 1. デプロイ（自分の PC で）
AWS CLI と SAM CLI を入れ、AWS の認証を済ませてから:
```bash
cd infra
# 初回だけ、プランと OS イメージの ID が今も有効か確認（違えば --parameter-overrides で指定）
aws lightsail get-bundles --region ap-northeast-1 --query "bundles[?ramSizeInGb==\`1.0\`].[bundleId,price]"
aws lightsail get-blueprints --region ap-northeast-1 --query "blueprints[?contains(blueprintId,'ubuntu')].blueprintId"
sam deploy                      # 設定は samconfig.toml。変更内容を確認してから y
./print-env.sh                  # /etc/dpt/env に書く S3 とアクセスキーの行を表示
```
SSH 元を自分の IP に絞るときは `sam deploy --parameter-overrides SshAllowedCidr=203.0.113.4/32`。
変更はテンプレートを直して `sam deploy` し直すだけです。

### 2. インスタンスの初期設定
Lightsail のコンソールからデフォルト鍵を落とすか、ブラウザの SSH で接続し:
```bash
# private リポジトリなので、読み取り専用の Deploy key か fine-grained token で clone
sudo git clone https://github.com/karifol/disclosure-paper-trader /opt/dpt
sudo bash /opt/dpt/deploy/setup.sh
sudo nano /etc/dpt/env          # print-env.sh の出力と、J-Quants・Anthropic の API キーを記入
```

### 3. 動作確認
```bash
sudo -u dpt bash -c 'set -a; source /etc/dpt/env; /opt/dpt/.venv/bin/python -m dpt status'
tail -f /var/log/dpt/poll.log
```
ダッシュボードは S3 の `report/index.html` です（非公開）。手元で
`aws s3 presign s3://<バケット>/report/index.html --expires-in 3600` を実行すると 1 時間有効な URL が出ます。

更新するとき: `cd /opt/dpt && sudo git pull && sudo /opt/dpt/.venv/bin/pip install -q /opt/dpt`

## ローカル開発

```bash
python -m venv .venv && . .venv/bin/activate
pip install -e '.[dev]'
pytest
```
テストは J-Quants と Claude を偽物に差し替えて動くので、API キーは不要です。
`DPT_AGENT=stub` にすると Claude を呼ばずに一連の流れを試せます。

## 未対応・要確認
- TOPIX 比の超過リターン（現状のダッシュボードは生の値動き）。
- 配当の反映（株式分割は `AdjFactor` で反映済み）。
- J-Quants `/fins/summary` の項目名は未確認のため、取得したレコードをそのまま LLM に渡している。
- 実際の 1 件あたり LLM 費用は稼働後に計測して見積もりを更新する。
