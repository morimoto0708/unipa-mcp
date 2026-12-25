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
> まだ正式公開前です。コンテナの確認と、完成したサーバーを実際のポータルにつなぐ確認が残っています。

ポータルの認証情報を置くので、必ず自分で管理しているマシンで動かしてください。自動アクセスについては大学の規則に従い、必要がないのにアクセスの上限を引き上げないでください。

## セットアップ

Docker Composeが使えるLinuxサーバー（ARM64またはx86-64）、ドメイン名、HTTPSを受け持つリバースプロキシが必要です。

### 1. 認証情報のファイル

サーバーは、ユーザーID、パスワード、アクセストークンをファイルから読みます。プロジェクトのディレクトリで、次のコマンドをbashで実行してください。ユーザーIDとパスワードの入力を求められますが、入力した文字は画面に出ません。

```sh
install -d -m 0700 secrets
rm -f secrets/mcp_token
openssl rand -hex 32 > secrets/mcp_token
for name in portal_user_id portal_password; do
  rm -f "secrets/$name"
  IFS= read -rsp "$name: " value; echo
  printf '%s' "$value" > "secrets/$name"
done
unset value
chmod 0444 secrets/*
```

このディレクトリに入れるのは自分だけです。中のファイルは誰でも読める設定ですが、これは、Dockerがファイルを所有者と権限を変えずにコンテナへ渡し、サーバーがその中でユーザー10001として動くためです。ディレクトリの権限は緩めないでください。`secrets/`はGitの管理対象外で、イメージにも入りません。別の場所に置くときは`SECRETS_DIR`を設定します。

### 2. 設定

```sh
cp .env.example .env
```

`PORTAL_BASE_URL`にはポータルのアドレスを`/uprx/`まで含めて書き、`PUBLIC_HOST`にはサーバーのホスト名を書きます。ほかの設定は[.env.example](.env.example)で説明しています。`.env`には、パスワードやトークンを絶対に書かないでください。

保管データは、Dockerが管理するボリュームに入ります。代わりに特定のディレクトリを使うときは、ユーザー10001用に作成し、`ARCHIVE_PATH`を設定します。

```sh
sudo install -d -m 0700 -o 10001 -g 10001 /srv/notices-archive
```

このディレクトリはほかの用途に使わないでください。サーバーは起動するたびに、その中の`cache`ディレクトリを空にします。また、同じ保管データで2つのサーバーを動かさないでください。

### 3. 起動

```sh
docker compose up -d --build
curl http://127.0.0.1:8765/healthz   # HOST_ADDRESSを設定した場合はそのアドレス
```

`{"status":"ok"}`と返れば、サーバーは動いています。起動しないときは`docker compose logs`を見てください。足りない設定や誤った設定の名前が出ます。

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

ほかのサービスと同じホスト名を使うときは、`/notices`のようなパスを決めます。`.env`に`PUBLIC_PATH=/notices`と書いて`docker compose up -d`を実行し、既存の`server`ブロックに次を加えます。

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
3. **Sign-in method**で**API key**を選んで`secrets/mcp_token`の中身を貼り付け、**Send as**で**Authorization: Bearer**を選びます。
4. **Add**を押し、Claudeに掲示の一覧を頼んでみます。

Claude Codeでは次のコマンドを使います。

```sh
claude mcp add --transport http notices https://notices.example/mcp \
  --header "Authorization: Bearer $(cat secrets/mcp_token)"
```

トークンを持っている人は、誰でもあなたの掲示を読めます。トークンを替えるときは、`secrets/mcp_token`を消し、手順1の`openssl`と`chmod`のコマンドをもう一度実行してから、`docker compose up -d --force-recreate`を実行します。既存のコネクタのサインイン設定は変更できないので、コネクタは一度削除して登録し直してください。

## 架空の掲示で動作を確認する

ポータルにつながずに、コンテナとクライアントの接続を確かめる手順です。ポータルの認証情報は要りません。専用のプロジェクト名を使うので、架空の掲示が本番の保管データに混ざることもありません。プロジェクトのディレクトリで、すべて同じシェルで実行してください。シェルを開き直したときは、続ける前に`export`の2行だけをもう一度実行します。

```sh
export COMPOSE_PROJECT_NAME=notices-check HOST_ADDRESS= HOST_PORT=8766 ARCHIVE_PATH=
export PORTAL_BASE_URL=https://portal.invalid/uprx/ SECRETS_DIR="$HOME/notices-check-secrets"
install -d -m 0700 "$SECRETS_DIR"
rm -f "$SECRETS_DIR"/{portal_user_id,portal_password,mcp_token}
echo nobody > "$SECRETS_DIR/portal_user_id"
echo nothing > "$SECRETS_DIR/portal_password"
openssl rand -hex 32 > "$SECRETS_DIR/mcp_token"
chmod 0444 "$SECRETS_DIR"/*
docker compose build
docker compose run --rm -T --entrypoint python notices-mcp - /data < tools/dummy_archive.py
docker compose up -d
```

最後から2番目のコマンドは、添付ファイルごとに合言葉を表示します。合言葉はクライアントに教えないでください。クライアントが合言葉を答えられれば、ファイルを読めたと分かります。続いて、新しいトークンでポート8766に接続します。同じマシンのClaude Codeなら次のとおりです。

```sh
claude mcp add --transport http notices-check http://127.0.0.1:8766/mcp \
  --header "Authorization: Bearer $(cat "$SECRETS_DIR/mcp_token")"
```

`list_notices`はポータルにつながらないので、状態を`stale`と報告し、架空の掲示を表示します。いちばん大きい添付ファイルは`MAX_BINARY_BYTES`の標準値を超えています。そのためバイナリでは取得を断られ、base64で多数に分割した形でだけ取得できます。

終わったら、同じシェルで、接続の設定、コンテナ、架空の掲示を消します。

```sh
claude mcp remove notices-check
docker compose down --volumes
rm -f "$SECRETS_DIR"/{portal_user_id,portal_password,mcp_token} && rmdir "$SECRETS_DIR"
unset COMPOSE_PROJECT_NAME HOST_ADDRESS HOST_PORT ARCHIVE_PATH PORTAL_BASE_URL SECRETS_DIR
```

`--volumes`は、最初の行で名前を付けたプロジェクトの保管データを消します。これらの変数を設定していないシェルで実行すると、本番の保管データが消えます。

## 運用

### 保管データの中身

保管データには、個人宛を含む掲示と添付ファイルが入っています。暗号化されないので、暗号化したディスクを使ってください。認証情報は入っていません。ただし、ポータルに認証情報を拒否された後は、認証情報が変わったことに気づくための、ソルト付きの照合値が入ります。

### ログ

`docker compose logs`には、呼び出しごとに時刻、ツール名、結果の件数、エラーコードが出ます。題名、本文、ファイル名、アドレスは出ません。

### バックアップ

データが食い違わないよう、サーバーを止めてからコピーします。実行中の呼び出しがあると、先に掲示を未読へ戻すため、停止に最長75秒かかることがあります。Dockerが管理するボリュームの場合は次のとおりです。

```sh
docker compose stop
(umask 077; docker run --rm -v notices-mcp_archive:/data:ro python:3.14-slim-trixie \
  tar -C /data -cz . > notices-backup.tar.gz)
docker compose start
```

`ARCHIVE_PATH`を設定している場合は、ここでも復元のときも、`notices-mcp_archive`をそのパスに置き換えます。バックアップの中の掲示は暗号化されていないので、暗号化して保存してください。

空の保管場所に復元するには、次のようにします。

```sh
docker compose down
docker run --rm -i -v notices-mcp_archive:/data python:3.14-slim-trixie \
  tar -C /data -xz < notices-backup.tar.gz
docker compose up -d
```

`docker compose down -v`を実行すると、ボリュームと一緒に保管データも消えます。

### 警告 `archive_capacity`: 保管場所がいっぱい

サーバーは新しい保管を止めますが、保管済みのものは消しません。新しい掲示は、引き続きポータルから直接取得して返します。使用量と上限は警告に書かれています。

- 上限に達した場合は、`df -h`でディスクの空きを確かめ、`.env`の`ARCHIVE_LIMIT_MB`を増やして`docker compose up -d`を実行します。
- ディスクがいっぱいの場合は、空きを作ります。空きができると、サーバーは自動で保管を再開します。保管場所を移すときは、サーバーを止め、所有者を保つ`sudo cp -a`で新しいディレクトリにコピーし、`ARCHIVE_PATH`を設定して`docker compose up -d`を実行します。

保管を止めている間に取得した掲示は、ポータルに残っているうちにもう一度取得すると保管されます。

### 警告 `login_stopped`: ポータルが認証情報を拒否した

アカウントがロックされないよう、サーバーは一度拒否されるとログインをやめます。再起動しても再開しません。保管済みの掲示は引き続き読めます。まず、ブラウザでログインできるかを確かめてください。

- ユーザーIDかパスワードが間違っていた場合や変わった場合は、セットアップの手順1の`for`から`chmod`までをもう一度実行し、`docker compose up -d --force-recreate`を実行します。サーバーは変更に気づき、ログインを再開します。
- ポータル側の不具合などで、認証情報が正しい場合は、サーバーを動かしたまま停止を解除します。

  ```sh
  docker compose exec notices-mcp python -m notices_mcp clear-login-stop
  ```

### 警告 `archive_write_failed`: 保管データに書き込めない

`df -h`と`docker compose logs`を確かめてください。`ARCHIVE_PATH`を設定している場合は、ディレクトリの所有者がユーザー10001かどうかも確かめます。

### 警告 `survey_reminder`: 未回答のアンケートがある

ログイン時に、ポータルが未回答のアンケートを知らせています。ブラウザで回答してください。サーバーが回答することはありません。

### 更新

バックアップを取り、プロジェクトの新しい版を取得して、`docker compose up -d --build`を実行します。保管データは残ります。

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
