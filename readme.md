# CHM Utils

A custom python package with common utilities.
```
pip install git+https://github.com/chmedia-data/chm-utils
```

To split python dependencies into different groups, one can install dependency groups separately: `pip install "chm_utils[auth,snowflake] git+https://github.com/chmedia-data/chm-utils"`

## Testing
One can execute `pytest` in a local environment or use `just test` for dockerized tests.

## Features
### Serverless Environment Resolution
With CLI:
```bash
chm_utils sls.get_env --sls_env_path functions.myfunction.environment
# or before script exec
export `chm_utils sls.get_env --sls_env_path functions.myfunction.environment` && python main.py
```

In python:
```python
from chm_utils import sls
sls.set_env(env_path='functions.myfunction.environment')
```

### Livingdocs Rendering
Renders a Livingdocs article to markdown. Pure functions, standard library only —
no extra dependencies. It lives here because several consumers need *identical*
rendering: chm-stream embeds the output, chm-mcp serves it as retrieval context,
and any divergence between them silently changes what search returns.

```python
from chm_utils.livingdocs import publication_to_markdown, header_text, is_ticker

# defaults are tuned for embedding: capped length, tickers reduced, no image URLs
markdown = publication_to_markdown(document)
kicker   = header_text(document)                           # "Kicker\nTitle"

# for display or LLM context instead — full length, all posts, images kept
full = publication_to_markdown(
    document, max_chars=None, max_ticker_posts=None, include_images=True
)
```

A `document` is any mapping with `content`, and optionally `metadata`,
`systemdata` and `custom` — the shape of both the collector's webhook payload and
a row of `chm_core_prod.content.articles_v2`.

Component handling is derived from an inventory of all 69 component types in the
archive; unknown components degrade to plain paragraphs rather than vanishing.
`publication_to_markdown` caps output at `MAX_EMBED_CHARS` (8000) on a paragraph
boundary, and for live tickers — which average ~57k characters and reach 300k —
keeps the header plus the newest `MAX_TICKER_POSTS` (5) posts. Pass
`max_chars=None` / `max_ticker_posts=None` to render the whole document.

### Feed Config Resolution
Resolves a feed config into the concrete config for one `portal:variant`. Pure
functions, standard library only. Shared so that the consumers which validate
these configs and the ones which apply them resolve them identically.

```python
from chm_utils.feed_configs import get_portal_variant_configs

configs = get_portal_variant_configs(feed_config, portals=['p1'])
# {'p1:variant_a': {...}, 'p1:default': {...}}
```

Two layers: `$portals`/`$variants` dicts collapse to the value matching the
portal or variant (exact match, then longest fnmatch pattern, then `default`),
then the variation's `overrides` are applied by dot-path on top. Overrides are
read from each entry of a `variants` array, and from the variation itself keyed
by its `variant_id` for variations that assign a single variant.

Which `portal:variant` combinations exist follows `COHORT_GROUPS`, which maps
every cohort to the reader groups it covers (`subs`, `registered`,
`anonymous`; `loggedin` is `subs` and `registered`, `nonsubs` is `registered`
and `anonymous`) and mirrors `groups` in chm-configs `configs/org/cohorts.yml`.
Allocation pools are the groups: a variation draws on every group of its
cohort, in config order, and is kept while one of them has share left. A
`loggedin` experiment after a `subs` variation still serves `registered`, and a
default is kept while any group is left. A cohort missing from `COHORT_GROUPS`
raises `ValueError`, as the api refuses it too.

## Clients
### Snowflake
A small snowflake wrapper using common environment variables as connection settings and frequently used SQL to pandas DataFrame helper function `get_query_df`:

```python
from chm_utils.clients import Snowflake
snowflake = Snowflake()
df = snowflake.get_query_df("select * from some_table limit 10")
```

To make sure optional dependencies are installed use: `pip install "chm_utils[snowfalke] git+https://github.com/chmedia-data/chm-utils"`

Following environment vars will be considered:
- SNOWFLAKE_ACCOUNT
- SNOWFLAKE_USER
- SNOWFLAKE_PRIVATE_KEY
- SNOWFLAKE_PRIVATE_KEY_PWD
- SNOWFLAKE_ROLE
- SNOWFLAKE_WAREHOUSE


## Extensions

### Auth
With the `auth` extension, one can use either [basic](https://developer.mozilla.org/en-US/docs/Web/HTTP/Authentication) or [cookie](https://flask.palletsprojects.com/en/stable/quickstart/#sessions) based authentication methods for various web interfaces.

#### Basic
For basic authentication to work, one has to set `AUTH_BASIC_USER` and `AUTH_BASIC_PWD`. Then one can use our custom decorator to protect routes

```python
from flask import Flask
from chm_utils.ext import auth

flask = Flask(__name__)

@flask.route('/',methods=['GET'])
@auth.basic_required
def send_response():
    return 'Ok!'
```

#### OIDC client
The way to log users in to a new app. The app is a client of [chm-auth](https://github.com/chmedia-data/chm-auth) and keeps the user in its own session cookie, which no other host receives.

```python
from flask import Flask
from chm_utils.ext import auth

flask = auth.register_client(Flask(__name__))

@flask.route('/')
@auth.login_required
def send_response():
    return auth.current_user()['email']
```

Register the client in chm-auth with `<origin>/auth/callback` as its redirect URI: `just cli register prod my-app --scope "openid email profile" --redirect-uri https://my-app.data.chmedia.ch/auth/callback`.

| Variable | Default |
|---|---|
| `AUTH_CLIENT_ID` | required |
| `AUTH_CLIENT_SECRET` | required, also the source of the session key |
| `AUTH_ISSUER` | `https://auth.data.chmedia.ch` |

`register_client` sets the app's Flask session config and adds `/auth/login`, `/auth/callback` and `/auth/logout`; `url_prefix` moves them. Link to `/auth/logout`, not to chm-auth: it ends the app's session too. A login lasts one day from the Microsoft login. `current_user()` returns `email`, `name` and `auth_time`. Background requests without a login get a 401 instead of a redirect.

#### Cookie
The older way: every `chmedia.ch` host receives this cookie and could reuse it, so move apps to the OIDC client.

[chm-auth](https://github.com/chmedia-data/chm-auth) sets a session token cookie (`chmdtoken`) after the Microsoft login: an RS256 JWT with audience `chm-session`. `login_required` verifies it against the issuer's public keys at `{AUTH_ISSUER}/.well-known/jwks.json`, so a service needs no shared secret to authenticate users and cannot mint sessions itself. Users without a valid token are redirected to `AUTH_REDIRECT_URI?next=<current url>`.

| Variable | Default |
|---|---|
| `AUTH_REDIRECT_URI` | required, e.g. `https://auth.data.chmedia.ch/login` |
| `AUTH_ISSUER` | `https://auth.data.chmedia.ch` |
| `AUTH_TOKEN_COOKIE_NAME` | `chmdtoken` |

The service must reach the issuer over HTTPS to fetch the keys (cached for an hour). If it cannot, requests fail with a 500 instead of looping through the login.

`auth.current_user()` returns the verified claims (`email`, `name`, `tid`, `oid`, ...) or `None`. Key stored user data on `oid`, the Entra object id: unlike the email, it is never reassigned. Read the user from there, not from the Flask `session`. A service that keeps its own state in the Flask session needs its own `SECRET_KEY` and session cookie name.
```python
from flask import Flask
from chm_utils.ext import auth

flask = Flask(__name__)

@flask.route('/')
@auth.login_required
def send_response():
    return 'Ok!'
```

With dash one can register an instance like this:
```python
from dash import Dash
from chm_utils.ext import auth

dash = Dash(__name__)
dash = auth.register_dash(dash)
```