# notices-mcp

[English](README.en.md)

大学ポータルの掲示を、ClaudeなどのMCPクライアントから読めるようにする、セルフホスト型のMCPサーバーです。ポータルの認証情報はクライアントに渡りません。

- ツールは`list_notices`、`get_notices`、`get_attachment`の3つで、どれも読み取り専用です。
- ログインはサーバーが自動で行います。ユーザーIDとパスワードの送信先はポータルだけです。
- ポータルで未読だった掲示は、未読のまま残ります。
- 取得した掲示は添付ファイルも含めて保管し、ポータルから消えた後も読めます。
- ポータルへのアクセスは意図的に遅くしています。ツールの呼び出しは10秒以上、リクエストは1秒以上の間隔をあけ、リクエストは1時間に200回までです。

> [!IMPORTANT]
> 対応しているのは、UNIVERSAL PASSPORT RXで動く1つのポータルだけです。開発もそのポータルだけを対象にしています。ほかの大学のポータルでは試しておらず、対応していません。
>
> まだ正式公開前です。HTTPSを通したClaudeからの接続の確認が残っています。

ポータルの認証情報を置くので、必ず自分で管理しているマシンで動かしてください。自動アクセスについては大学の規則に従い、必要がないのにアクセスの上限を引き上げないでください。

## セットアップ

Docker Composeが使えるLinuxサーバー（ARM64またはx86-64）、ドメイン名、HTTPSを受け持つリバースプロキシが必要です。

### 1. イメージ

プロジェクトのディレクトリで実行します。

```sh
docker build -t universal-passport-mcp .
```

サーバーの動作に必要なのは、このイメージと[docker-compose.yml](docker-compose.yml)だけです。同じ種類のプロセッサを積んだ別のマシンで動かすときは、イメージを転送し、`docker-compose.yml`もコピーします。

```sh
docker save universal-passport-mcp | ssh SERVER docker load
```

### 2. 起動

`notices-mcp`のような専用のディレクトリに`docker-compose.yml`を置き、同じ場所に`.env`ファイルを作ります。

```ini
PORTAL_BASE_URL='https://portal.example/uprx/'
PORTAL_USER_ID='your user ID'
PORTAL_PASSWORD='your password'
```

ポータルのアドレスは`/uprx/`まで含めて書きます。値を単一引用符で囲むと、`$`や`#`などの文字もそのまま使えます。パスワードに単一引用符が含まれる場合は`\'`と書いてください。`.env`を使わず、`docker-compose.yml`の`${…}`の代わりに直接書いても構いません。その場合は、そのファイルを`.env`と同じように保護してください。直接書くときも値は単一引用符で囲みます。囲まないと、`0123456`のようなユーザーIDが別の数値に変わってしまいます。また、`$`は`$$`、単一引用符は`''`と書きます。パスワードが`\`で終わる場合や、単一引用符の直前に`\`がある場合は、`.env`には書けないので、こちらの方法を使ってください。続いて、サーバーを起動します。

```sh
chmod 600 .env
docker compose up -d --wait --wait-timeout 60
curl http://127.0.0.1:8765/healthz   # HOST_ADDRESSを設定した場合はそのアドレス
```

`{"status":"ok"}`と返れば、サーバーは動いています。起動しないときは`docker compose logs`を見てください。足りない設定や誤った設定の名前が出ます。残りのファイルは、初回の起動時に自動で作られます。

| パス | 内容 |
|------|------|
| `data/` | 保管データ。ほかの用途に使わず、2つのサーバーで共有しないでください。 |
| `config/config.toml` | そのほかの全設定と、その標準値 |
| `config/mcp_token` | クライアント用のアクセストークン。インストールごとに異なるランダムな値 |

どちらのディレクトリも、サーバーを動かすユーザー10001が所有し、このユーザーとrootだけが読めます。権限は緩めないでください。なお、このマシンでDockerを使える人は、パスワードも読めます。

### 3. 設定

`config/config.toml`をrootで編集します。HTTPSで接続する場合は、`PUBLIC_HOST`にサーバーのホスト名を書きます。ほかの設定はそのままで構いません。編集したら、サーバーを再起動します。

```sh
docker compose restart
```

`.env`か`docker-compose.yml`を変えたときは、代わりに`docker compose up -d`を実行します。

### 4. HTTPS

コンテナは暗号化しないHTTPだけを受け付け、標準ではポートを`127.0.0.1`にだけ公開します。Claudeはインターネットからポート443に接続するので、コンテナの外のリバースプロキシでHTTPSにする必要があります。次は、同じマシンのnginxで専用のホスト名を使う例です。

```nginx
server {
    listen 443 ssl;
    server_name notices.example;
    ssl_certificate     /etc/letsencrypt/live/notices.example/fullchain.pem;
    ssl_certificate_key /etc/letsencrypt/live/notices.example/privkey.pem;

    location = /mcp {
        proxy_pass http://127.0.0.1:8765;
        proxy_set_header Host $host;
        proxy_read_timeout 240s;
    }
}
```

ほかのサービスと同じホスト名を使うときは、`/notices`のようなパスを決めます。`config/config.toml`に`PUBLIC_PATH = "/notices"`と書いて`docker compose restart`を実行し、既存の`server`ブロックに次を加えます。

```nginx
location = /notices/mcp {
    proxy_pass http://127.0.0.1:8765;
    proxy_set_header Host $host;
    proxy_read_timeout 240s;
}
```

この場合、Claudeに登録するアドレスは`https://notices.example/notices/mcp`です。プロキシがパスを取り除いて転送する構成でも動きます。

- `Host`は書き換えずに転送し、`PUBLIC_HOST`と一致させてください。一致しないと、サーバーは421を返します。
- `proxy_read_timeout`は`RESPONSE_TIME_SECONDS`より長くしてください。
- 守りをトークンだけに頼らないよう、必要なアドレスからの接続だけを許可してください。Claudeの接続元は、Anthropicが[一覧を公開しています](https://platform.claude.com/docs/en/api/ip-addresses)。nginxでは`location`ブロックに、その各アドレスと、Claude Codeを使う各マシンのアドレスを1つずつ`allow`の行で書き、最後に`deny all;`と書きます。

#### プロキシが別のマシンにある場合

プロキシが同じネットワークの別のマシンで動いているときは、そのネットワークでのこのマシンのアドレス（例: `192.168.1.20`）を`.env`の`HOST_ADDRESS`に書き、`docker compose up -d`を実行します。`proxy_pass`にも同じアドレスを使います。`0.0.0.0`は使わないでください。このマシンがつながるすべてのネットワークにポートが開きます。

プロキシとサーバーの間は暗号化されません。そこの通信を読める人には、トークンも掲示の内容も見えます。信頼できるネットワークだけで使うか、WireGuardなどのVPNで2台をつなぎ、`HOST_ADDRESS`にVPN側のアドレスを設定してください。

接続できる相手はプロキシだけに絞ってください。Dockerが公開するポートには`ufw`などのファイアウォールが効かないため、ルールは`DOCKER-USER`チェーンに入れます。プロキシのアドレスが`192.168.1.10`の場合は次のとおりです。

```sh
sudo iptables -I DOCKER-USER -p tcp -m conntrack --ctorigdstport 8765 --ctdir ORIGINAL \
  ! -s 192.168.1.10 -j DROP
```

このルールは、保存しておかないとマシンの再起動で消えます。設定したら、3台目のマシンから`curl http://192.168.1.20:8765/healthz`を実行し、応答がないことを確かめてください。

### 5. コネクタ

Claudeでの登録手順です（2026年12月時点。TeamプランとEnterpriseプランでは組織の設定から行います）。

1. [Connectors](https://claude.ai/customize/connectors)を開き、**+ Add**、**Add custom connector**の順に選びます。
2. `https://notices.example/mcp`のホスト名を自分のものに替えて入力します。パスを決めた場合はパスも含めます。アドレスにトークンを入れないでください。
3. **Sign-in method**で**API key**を選んで`config/mcp_token`の中身（`sudo cat config/mcp_token`で表示）を貼り付け、**Send as**で**Authorization: Bearer**を選びます。
4. **Add**を押し、Claudeに掲示の一覧を頼んでみます。

Claude Codeでは次のコマンドを使います。

```sh
claude mcp add --scope user --transport http notices https://notices.example/mcp \
  --header "Authorization: Bearer $(sudo cat config/mcp_token)"
```

トークンを持っている人は、誰でもあなたの掲示を読めます。トークンを替えるときは、`config/mcp_token`を消して`docker compose restart`を実行します。新しいトークンが自動で作られます。既存のコネクタのサインイン設定は変更できないので、コネクタは一度削除して登録し直してください。

## 架空の掲示で動作を確認する

ポータルにつながずに、コンテナとクライアントの接続を確かめる手順です。ポータルの認証情報は要りません。専用のディレクトリを使うので、架空の掲示が本番の保管データに混ざることもありません。イメージをビルドしてから、プロジェクトのディレクトリで実行してください。

```sh
mkdir notices-check
cp docker-compose.yml notices-check/
cd notices-check
cat > .env <<'END'
PORTAL_BASE_URL=https://portal.invalid/uprx/
PORTAL_USER_ID=nobody
PORTAL_PASSWORD=nothing
HOST_PORT=8766
END
docker compose run --rm -T --entrypoint python uniparx-mcp - /data < ../tools/dummy_archive.py
docker compose up -d
```

最後から2番目のコマンドは、添付ファイルごとに合言葉を表示します。合言葉はクライアントに教えないでください。クライアントが合言葉を答えられれば、ファイルを読めたと分かります。続いて、この環境のトークンでポート8766に接続します。同じマシンのClaude Codeなら次のとおりです。

```sh
claude mcp add --transport http notices-check http://127.0.0.1:8766/mcp \
  --header "Authorization: Bearer $(sudo cat config/mcp_token)"
```

`list_notices`はポータルにつながらないので、状態を`stale`と報告し、架空の掲示を表示します。いちばん大きい添付ファイルは`MAX_BINARY_BYTES`の標準値を超えています。そのためバイナリでは取得を断られ、base64で多数に分割した形でだけ取得できます。

終わったら、`notices-check`の中で、接続の設定、コンテナ、架空の掲示を消します。

```sh
claude mcp remove notices-check
docker compose down
cd ..
sudo rm -r notices-check
```

## 運用

### 保管データの中身

保管データには、個人宛を含む掲示と添付ファイルが入っています。暗号化されないので、暗号化したディスクを使ってください。認証情報は入っていません。ただし、ポータルに認証情報を拒否された後は、認証情報が変わったことに気づくための、ソルト付きの照合値が入ります。認証情報があるのは`.env`だけです。

### ログ

`docker compose logs`には、呼び出しごとに時刻、ツール名、結果の件数、エラーコードが出ます。題名、本文、ファイル名、アドレスは出ません。

### バックアップ

データが食い違わないよう、サーバーを止めてからコピーします。実行中の呼び出しがあると、先に掲示を未読へ戻すため、停止に最長75秒かかることがあります。`docker-compose.yml`のあるディレクトリで実行してください。

```sh
docker compose stop
sudo sh -c 'umask 077; tar -czf notices-backup.tar.gz data config'
docker compose start
```

バックアップの中の掲示とトークンは暗号化されていないので、暗号化して保存してください。`.env`は含まれません。

復元するときは、`data`と`config`がないディレクトリに`docker-compose.yml`と`.env`を置き、そこで次を実行します。

```sh
sudo tar -xpzf notices-backup.tar.gz
docker compose up -d
```

### 警告 `archive_capacity`: 保管場所がいっぱい

サーバーは新しい保管を止めますが、保管済みのものは消しません。新しい掲示は、引き続きポータルから直接取得して返します。使用量と上限は警告に書かれています。

- 上限に達した場合は、`df -h`でディスクの空きを確かめ、`config/config.toml`の`ARCHIVE_LIMIT_MB`を増やして`docker compose restart`を実行します。
- ディスクがいっぱいの場合は、空きを作ります。空きができると、サーバーは自動で保管を再開します。保管場所を移すときは、サーバーを止め、所有者を保つ`sudo cp -a`で`data`を新しい場所にコピーし、`docker-compose.yml`の`./data`を新しいパスに書き換えて、`docker compose up -d`を実行します。

保管を止めている間に取得した掲示は、ポータルに残っているうちにもう一度取得すると保管されます。

### 警告 `login_stopped`: ポータルが認証情報を拒否した

アカウントがロックされないよう、サーバーは一度拒否されるとログインをやめます。再起動しても再開しません。保管済みの掲示は引き続き読めます。まず、ブラウザでログインできるかを確かめてください。

- ユーザーIDかパスワードが間違っていた場合や変わった場合は、`.env`を直して`docker compose up -d`を実行します。サーバーは変更に気づき、ログインを再開します。
- ポータル側の不具合などで、認証情報が正しい場合は、サーバーを動かしたまま停止を解除します。

  ```sh
  docker compose exec uniparx-mcp python -m notices_mcp clear-login-stop
  ```

### 警告 `archive_write_failed`: 保管データに書き込めない

`df -h`と`docker compose logs`を確かめてください。`sudo ls -ln data`で、ファイルの所有者がユーザー10001かどうかも確かめます。

### 警告 `survey_reminder`: 未回答のアンケートがある

ログイン時に、ポータルが未回答のアンケートを知らせています。ブラウザで回答してください。サーバーが回答することはありません。

### 更新

バックアップを取り、新しいイメージをビルドするか読み込みます。使っている`docker-compose.yml`を新しい版と見比べてから、`docker compose up -d`を実行します。保管データ、設定、トークンは残ります。

## 開発

[uv](https://docs.astral.sh/uv/)が必要です。対応する版のPythonはuvがインストールします。

```sh
uv sync
uv run pytest
uv run ruff check
uv run ruff format --check
uv run pyright
```

テストが実際のポータルに接続することはありません。
