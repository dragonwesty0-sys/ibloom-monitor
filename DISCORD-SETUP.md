# iBLOOM の Discord コマンド

- `/更新` は GitHub Actions で監視を起動します。変更の有無や取得失敗時の要約は、既存の Webhook で監視通知チャンネルに届きます。
- `/商品 商品名:ポム` は保存した公開商品データを検索し、商品名、価格、在庫表示、公式リンク、データ取得時刻を実行者に返します。ひらがなとカタカナ、全角と半角を正規化します。価格や在庫を取り直す場合は `/更新` を実行します。

## 接続

1. [Discord Developer Portal](https://discord.com/developers/applications) で専用アプリを作り、対象サーバーへ `applications.commands` スコープで追加します。
2. Cloudflare Workers にこのコードをデプロイします。`wrangler.toml` と `worker.mjs` が同じフォルダにある場合は `npx wrangler deploy` を実行できます。Workers の有料プランに切り替える必要はありません。
3. Worker に `DISCORD_PUBLIC_KEY`、`ALLOWED_GUILD_ID`、`ALLOWED_USER_ID` を設定します。`GITHUB_DISPATCH_TOKEN` は専用リポジトリ `ibloom-monitor` だけを対象にして、Actions の Read and write を付けた fine-grained token を Worker の Secret として登録します。既存の Discord Webhook は GitHub Secrets に置きます。
4. Discord アプリの General Information にある Interactions Endpoint URL に Worker の HTTPS URL を登録します。
5. 専用アプリの対象サーバーにコマンドを一括登録します。下記は bash での例です。一括登録はそのアプリの対象サーバーのコマンドを置き換えます。

```bash
read -rp 'Discord application ID: ' IBLOOM_APP_ID
read -rp 'Discord server ID: ' IBLOOM_GUILD_ID
read -rsp 'Discord bot token: ' IBLOOM_BOT_TOKEN
printf '\n'
printf 'header = "Authorization: Bot %s"\n' "$IBLOOM_BOT_TOKEN" |
  curl --config - --fail-with-body --silent --show-error --request PUT \
    --header 'Content-Type: application/json' --data-binary @commands.json \
    "https://discord.com/api/v10/applications/${IBLOOM_APP_ID}/guilds/${IBLOOM_GUILD_ID}/commands"
unset IBLOOM_BOT_TOKEN
```

Discord の署名が有効で、指定サーバーと指定ユーザーが一致する場合のみコマンドを実行します。起動の応答と商品検索結果は実行者だけに表示します。
