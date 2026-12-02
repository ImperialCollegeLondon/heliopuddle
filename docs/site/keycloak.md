# Keycloak (OIDC) deployment

heliopuddle can authenticate users against an external OpenID Connect provider
such as Keycloak (`HELIOPUDDLE_AUTH_MODE=oidc`). The API accepts bearer tokens;
the UI signs users in through the provider (authorization code flow with PKCE).
All values below are placeholders: replace every `change-me`.

## 1. Configure the Keycloak client

In your realm create a client with:

| Setting | Value |
|---|---|
| Client ID | `heliopuddle` |
| Client authentication | on (a confidential client) |
| Standard flow | on |
| Direct access grants | on, only if clients log in with a username and password |
| Service accounts | on, only if machines use the `client_credentials` grant |
| Valid redirect URIs | `https://hp.example.org/*` (the UI's `/auth/callback` must be allowed) |
| Valid post logout redirect URIs | `https://hp.example.org/*` |
| Audience | an *Audience* mapper adding `heliopuddle` to the access token (Keycloak's default `aud` is `account`), or set `HELIOPUDDLE_OIDC_AUDIENCE` to match |

Then:

- Create **realm roles** named `hp-reader`, `hp-writer`, `hp-deleter`,
  `hp-operator`, `hp-client-storage-read-write` and `hp-admin`, and assign them
  to users. A project-scoped role is `<role>:<project>`, for example
  `hp-writer:demo` (`hp-admin` cannot be scoped).
- Make sure the token carries the roles at `realm_access.roles` (the default
  `roles` client scope does). Another location can be set with
  `HELIOPUDDLE_OIDC_ROLES_CLAIM`.
- Copy the client secret from the client's Credentials tab.

A ready-made realm with all of this is in the repository's
[`examples/keycloak`](https://github.com/ImperialCollegeLondon/heliopuddle/tree/main/examples/keycloak)
directory (demo only: fixed passwords, plain http).

## 2. Run heliopuddle

The issuer must equal the token's `iss` exactly (no trailing slash), and both
browsers and heliopuddle must reach Keycloak at that address. heliopuddle reads
the provider's discovery document at startup and stops with a message naming the
setting if it cannot.

```yaml
services:
  heliopuddle:
    image: heliopuddle/heliopuddle:latest
    restart: unless-stopped
    ports:
      - "8080:8080"
    environment:
      HELIOPUDDLE_AUTH_MODE: oidc
      HELIOPUDDLE_OIDC_ISSUER: https://keycloak.example.org/realms/heliopuddle
      HELIOPUDDLE_OIDC_CLIENT_ID: heliopuddle
      HELIOPUDDLE_OIDC_CLIENT_SECRET: change-me
      # Needed when several heliopuddle processes share sessions (at least 32 characters):
      # HELIOPUDDLE_AUTH_SECRET_KEY: change-me-change-me-change-me-change-me
    volumes:
      - hp-state:/var/lib/heliopuddle
      - hp-data:/data
      # - ./projects:/config:ro

volumes:
  hp-state:
  hp-data:
```

The same variables work with `heliopuddle server start` outside Docker, or in an
env file passed with `--env-file`.

`HELIOPUDDLE_OIDC_INTROSPECT` defaults to `sensitive`: for routes needing
`hp-deleter`, `hp-client-storage-read-write` or `hp-admin`, heliopuddle asks
Keycloak whether the token is still active, which needs the client secret. Set it
to `off` to validate tokens locally only, or `always` to check every route.

## 3. Use it

- UI: open the site; you are redirected to Keycloak to sign in.
- Python client: `HelioPuddleClient(url, "demo", client_id="heliopuddle",
  client_secret="change-me")` for a service account, or `username=` and
  `password=`.
- CLI: pass a token with `--token` or `HELIOPUDDLE_TOKEN`.

Behind a TLS-terminating proxy, make sure the proxy forwards the original scheme
and host so the redirect URI heliopuddle builds matches one allowed in Keycloak.

## Keycloak on a private network

When heliopuddle and Keycloak run behind the same reverse proxy, browsers reach
Keycloak at its public address (the issuer) but heliopuddle may not: the public
host name may not resolve inside the private network, or its certificate may not
be trusted there. Point heliopuddle at the discovery document on the address it
can reach, and let Keycloak answer with the right address for each caller:

```yaml
    environment:
      HELIOPUDDLE_OIDC_ISSUER: https://portal.example.org/auth/realms/myrealm
      HELIOPUDDLE_OIDC_DISCOVERY_URL: http://keycloak:8080/auth/realms/myrealm/.well-known/openid-configuration
```

Keycloak needs `KC_HOSTNAME` set to its public URL (so tokens carry the public
issuer and browsers are sent to the public login page) and
`KC_HOSTNAME_BACKCHANNEL_DYNAMIC=true` (so the token, key and introspection
endpoints in that document use the private address). heliopuddle checks the
document's issuer against `HELIOPUDDLE_OIDC_ISSUER` and uses its endpoints as
they are.

`GET /api/v1/auth/config` then announces the **private** token endpoint.
Clients on the private network fetch their tokens there, but a client
elsewhere cannot reach it: `heliopuddle user login` with a password, and a
client built with a username and password or a client secret, fail outside
that network. Such a client passes a token it got from Keycloak itself
(`token=` or `--token`).

The discovery document and the key set (JWKS) decide which token signatures
heliopuddle trusts. Over plain http, as in the example above, anyone who can
tamper with that traffic could make heliopuddle accept tokens they signed, and
heliopuddle logs a WARNING at startup when the issuer is https but the
discovery URL or the key set URL is http. Prefer https on the private address
too, with a certificate from an internal CA that heliopuddle trusts (e.g. via
`SSL_CERT_FILE`), or keep that hop on an encrypted network (an encrypted
Docker overlay network, a VPN).

## Showing heliopuddle inside a portal

heliopuddle refuses to be shown in a frame by default
(`frame-ancestors 'none'`). A portal that embeds the UI in an iframe sets
`HELIOPUDDLE_FRAME_ANCESTORS` to the sources allowed to frame it, for example
`'self'` (with the quotes) for a portal on the same origin, or
`https://portal.example.org`. heliopuddle refuses to start with `*`, a
scheme-only source such as `https:` (both would let any site frame it) or a
non-ASCII host (write it in punycode). The portal must be on the same site as
heliopuddle (the same scheme and registrable domain, e.g.
`https://portal.example.org` and `https://files.example.org`, or a sub-path of
the portal as below): the UI's session cookie is `SameSite=Lax`, so browsers do
not send it inside a frame from another site, and the framed UI could never
sign in. Serve heliopuddle under a sub-path of the portal
with `HELIOPUDDLE_API_ROOT_PATH` and `HELIOPUDDLE_UI_ROOT_PATH` (e.g. `/files`),
and allow `https://portal.example.org/files/*` as a redirect URI of the client.
