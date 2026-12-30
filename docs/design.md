# Design

English · [简体中文](design.zh-CN.md)

API files: [account-service.yaml](api/account-service.yaml) for this service, and [app-integration.yaml](api/app-integration.yaml) for what each app backend adds.

## Who does what

| | Account service | Each app |
| --- | --- | --- |
| Email, password check, email codes | Yes | Never stored |
| Session tokens | Never issued | Issues its own |
| Display name | Only the default from sign-up | Its own copy, changed separately |
| Households, members and other data | Knows nothing about them | Its own |

Each service has its own process, database, keys and address. They can share one server or run on separate ones. None of them needs another to be online when it starts.

An account is identified by `account_id`, a random UUID that is never reused. Each app keeps its own integer ID and maps it to the UUID.

**Not included for now:** third-party sign-in, sign-in shared between the two apps on one phone, web sign-in, two-step verification, and deleting data from only one app.

## Sign in

1. The phone gets the salt and iterations with `POST /v1/prelogin`, then derives `auth_key` from the password.
2. The phone creates a random `verifier` and sends its SHA-256 as `challenge`, together with the email address, `auth_key` and app name, to `POST /v1/login`. It gets a login code that lasts 60 seconds.
3. The phone sends the login code and `verifier` to its own app with `POST /api/auth/session`.
4. The app backend redeems the code with `POST /internal/v1/grants/redeem`, using its own service key.
5. The app creates the local account, the personal space and a session, and returns its own token.

A code works once, in one app, and only with its `verifier`. Registering and resetting the password also return a login code.

If the phone does not get a reply, it starts again from step 1. The app backend can retry step 4 safely with the same `redemption_id`.

## Key derivation

1. PBKDF2-HMAC-SHA256 over the password as UTF-8, with a 16-byte salt and at least 600,000 iterations, gives a 32-byte master key. The phone refuses fewer iterations.
2. HKDF-SHA256 with a zero salt gives two 32-byte keys. The label `account-service/v1/auth` gives `auth_key`. The label `account-service/v1/enc` gives a key for future encryption, and it never leaves the phone.

These labels cannot change once people have accounts. Treat `auth_key` like a password: never log it, never follow a redirect to another host with it, and discard it after use.

## Sessions

- An app stores only the SHA-256 of a token. A session ends after 30 days without use.
- Checking a token uses only the app's own database.
- Each app lists its devices and can sign out any of them. This needs neither a password nor the account service.

### Learning about a password change

Each account has a `session_version` that only goes up. Changing or resetting the password and signing out everywhere each raise it by 1. A session remembers the value from when it was created, and the app remembers the highest value it has seen for the account.

**On every request, the app checks that the account is not deleted and that the session's value is not lower than the account's.** Otherwise it returns 401 `session_invalid`. Deleting old sessions when a change arrives is not enough, because a sign-in already under way could still leave one behind.

New values arrive in two ways:

1. **Hint:** right after a change, the account service calls `POST /api/internal/account-changed`. The app then reads the real status itself.
2. **Polling:** every 60 seconds, each app sends its account IDs to `POST /internal/v1/accounts/status`, up to 500 at a time.

| Status | What the app does |
| --- | --- |
| `active`, higher value | Save it. Older sessions stop working |
| `active`, same value | Nothing |
| `active`, lower value | Keep the current value. Raise an alert if it happens twice in a row |
| `deleted` | Sign out at once and start the cleanup below |
| `active` after `deleted` | Stay signed out, stop the cleanup and raise an alert |
| `unknown` | Change nothing and raise an alert |
| Timeout, bad format, missing or extra accounts, wrong `service_id` | Discard the whole batch |

If an app cannot reach the account service, signed-in people carry on. Any password change or deletion takes effect in that app once the connection is back.

## Actions that need the password

The phone sends these straight to the account service, each time with `account_id` and `auth_key`. The account service issues no long-lived token, so a stolen app token is not enough.

- **Change the password:** both apps sign out on every device. The current device gets a login code and signs in again.
- **Change the email address:** needs the password, then a code sent to the new address. Nobody is signed out.
- **Sign out everywhere:** both apps, all devices, including this one.
- **Actions inside an app, such as removing a member:** the phone gets a confirmation code from `POST /v1/confirmations` and sends it to the app in `X-Action-Confirmation`. The app redeems it with the request's `Idempotency-Key` as `redemption_id`, checks the account, action and resource, and checks permission again. A retry of the same request works, and a different request fails.

If the reply to a password change is lost, the phone tries to sign in with the new password. If the reply to registration is lost, the phone signs in with the same password.

## Delete an account

1. The account service erases the email address, password check and codes. It keeps only `account_id`, the time and the `deleted` state.
2. Both apps sign the person out as soon as they learn about it.
3. A nightly job cleans up the app's data at least 20 hours later, and only if the status is still `deleted`. Personal spaces are deleted. In a shared household only this person is removed, unless nobody else is left.
4. The app remembers the `account_id` and refuses it from then on.

`unknown` never counts as deleted. If more than 3 accounts and more than 20% of all accounts are due in one night, the job stops and raises an alert.

## Import households

The pet_manager backend calls `POST /api/internal/households/list` on stock_manager with its own service key. It is read-only and returns household names, plus each member's `account_id`, name and color. It never returns email addresses, stock or recipes.

## When something is down

| Down | Already signed in | New sign-in | Also unavailable |
| --- | --- | --- | --- |
| stock_manager | pet_manager works | pet_manager works | Importing households and inviting their members |
| pet_manager | stock_manager works | stock_manager works | Nothing |
| Account service | Both apps work | Not available | Registering, changing the password, removing members, deleting the account |
| Email delivery | Both apps work | Works | Registering, resetting the password, changing the email address |

Only 401 `session_invalid` returns the phone to the sign-in page. A 503 or no network keeps the person signed in. Records not yet uploaded are kept for that `account_id` and are never uploaded under another account.

## Host it yourself

- Enter only the app server's address in an app you build yourself. The app finds the account service with `GET /api/auth/config`. The App Store version uses fixed addresses.
- Each app will provide a Compose file that starts the app, the account service and their databases with one command. Both apps can share one account service.
- Email can be turned off explicitly. Registration then needs no code, and an administrator resets passwords on the server.
