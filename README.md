# disclosure-paper-trader

LLM（Claude）が日本株の決算短信・業績修正を読んで判断し、実際のお金を使わずに
翌営業日の寄付きで仮想売買するペーパートレード環境です。判断はすべて改ざんできない
台帳に記録し、「その時点で手に入った情報だけで判断した」ことを後から証明できるようにします。

## 1日の流れ（日本時間）

| 時刻 | コマンド | 内容 |
| --- | --- | --- |
| 5分ごと | `dpt poll` | J-Quants の TDnet アドオンから新着開示を取得し、対象の開示を Claude が判断 |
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

## AWS（Lightsail）への構築

1. **Lightsail インスタンス**: 東京リージョン、Linux / Ubuntu 24.04 LTS、1GB プラン（月 7 ドル）。
   AWS CLI の場合（バンドル ID は `aws lightsail get-bundles` で確認）:
   ```bash
   aws lightsail create-instances --region ap-northeast-1 --instance-names dpt \
     --availability-zone ap-northeast-1a --blueprint-id ubuntu_24_04 --bundle-id <1GBのバンドルID>
   ```
   ファイアウォールは SSH（22）だけ開ければ十分です。
2. **S3 バケット**（東京リージョン）を作り、`deploy/iam-policy.json` のバケット名を書き換えて、
   そのバケットだけ触れる IAM ユーザーを作成し、アクセスキーを発行します。
3. インスタンスに SSH して、このリポジトリを `/opt/dpt` に置きます（private リポジトリなので、
   読み取り専用の Deploy key か fine-grained token を使います）。
   ```bash
   sudo git clone https://github.com/karifol/disclosure-paper-trader /opt/dpt
   sudo bash /opt/dpt/deploy/setup.sh
   ```
4. `/etc/dpt/env` に J-Quants の API キー、Anthropic の API キー、S3 の情報を記入します（`deploy/env.example` 参照）。
5. 動作確認:
   ```bash
   sudo -u dpt bash -c 'set -a; source /etc/dpt/env; /opt/dpt/.venv/bin/python -m dpt status'
   tail -f /var/log/dpt/poll.log
   ```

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
