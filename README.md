# food-bot

釧路高専 学生寮の献立 PDF を読み取り、Discord に通知する Bot。

## 機能

- 毎日 22:00（`.env` の `NOTIFY_HOUR` / `NOTIFY_MINUTE` で変更可）に翌日の献立を通知
- 好物を登録しておくと、翌日の献立に出るときにメンションでお知らせ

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
| `/debug [日付]` | PDF の解析状況を表示（デバッグ用） |

## セットアップ

```bash
python3 -m venv venv
venv/bin/pip install -r requirements.txt
cp .env.example .env   # DISCORD_TOKEN と CHANNEL_ID を設定
venv/bin/python food.py
```

好物の登録内容は `favorites.json` に保存されます（Git 管理対象外）。

## テスト

```bash
venv/bin/pip install pytest
venv/bin/python -m pytest tests
```
