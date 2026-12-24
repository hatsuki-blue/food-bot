# food-bot

釧路高専 学生寮の献立 PDF を読み取り、Discord に通知する Bot。

## 機能

- 毎日 22:00（`.env` の `NOTIFY_HOUR` / `NOTIFY_MINUTE` で変更可）に翌日の献立を通知
- 好物を登録しておくと、翌日の献立に出るときにメンションでお知らせ
- 長期休暇などの間は通知を停止でき、再開日を指定すると自動で再開

## コマンド

| コマンド | 説明 |
| --- | --- |
| `/menu [日付]` | 指定日の献立（省略で今日）。`4/1` `4月1日` `明日` などに対応 |
| `/tomorrow` | 明日の献立 |
| `/week [開始日]` | 7 日分の献立をまとめて表示（省略で今日から） |
| `/search キーワード [月]` | 料理名で検索（省略で今月） |
| `/favorite add キーワード` | 好物を登録 |
| `/favorite remove キーワード` | 好物の登録を解除 |
| `/favorite list` | 登録している好物を表示 |
| `/stop [再開日]` | 毎日の通知（好物のお知らせを含む）を停止。再開日は候補から選ぶか `1/8` のように入力（省略で無期限） |
| `/resume` | 停止中の通知を今すぐ再開 |
| `/debug [日付]` | PDF の解析状況を表示（デバッグ用） |

## セットアップ

```bash
python3 -m venv venv
venv/bin/pip install -r requirements.txt
cp .env.example .env   # DISCORD_TOKEN と CHANNEL_ID を設定
venv/bin/python food.py
```

好物の登録内容は `favorites.json`、通知の停止状態は `pause.json` に保存されます（Git 管理対象外）。

## 通知の停止と再開

- 再開日の `NOTIFY_HOUR` 時から通知が再開します（例: 再開日が 1/8 なら、最初の通知は 1/8 22:00 の「1/9 の献立」）
- 停止中に `/stop` をもう一度使うと再開日を変更できます
- 停止中も `/menu` などのコマンドは使えます

## テスト

```bash
venv/bin/pip install pytest
venv/bin/python -m pytest tests
```
