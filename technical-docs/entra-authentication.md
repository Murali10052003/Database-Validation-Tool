# Microsoft Entra ID Authentication

For an Azure PostgreSQL or Azure MySQL connection, select **Microsoft Entra ID** and
enter the database role (PostgreSQL) or Entra database user (MySQL) name as the
username, which can differ from the sign-in account. Azure MySQL needs an Entra
administrator configured on the server and an Entra user created in the database; the
access token is sent as the password over TLS (`mysql_clear_password`).

- **Browser sign-in (Docker and local):** enter **Application (client) ID** and
  **Directory (tenant) ID**, register the displayed **SPA redirect URI**, and click
  the source or target connection-test button. The Microsoft popup runs in the
  user's browser. Use the database resource tenant, including for guest access.
  The application needs Azure OSSRDBMS Database delegated `user_impersonation`
  permission and consent where required; the user also needs database permissions.
  No client secret is required. IDs stay in the current form session, not saved
  profiles. Source and target may use different registrations.
- **Local developer credentials (Windows backend only for this desktop setup):**
  set `$env:MV_ALLOW_LOCAL_ENTRA = "true"` in the terminal before starting Uvicorn.
  This uses the backend process's `DefaultAzureCredential` chain. A supported
  credential source must be signed in; Windows sign-in alone is not sufficient.
  Keep this opt-in disabled for distributed containers. Docker does not inherit
  Windows Azure CLI or VS Code credentials.

Browser mode never falls back to local credentials. Tokens remain in browser memory
and are supplied to the backend only for database operations. Reloading requires
testing/signing in again; a long operation that needs another connection after token
expiry may need restarting. Browser Entra support for Azure SQL/SQL Server is not
implemented (Azure PostgreSQL and Azure MySQL only). In CLI YAML, `auth_method: entra`
retains the default credential chain.

## Azure App Registration Setup (Browser Sign-In)

Browser sign-in uses the MSAL.js SPA (authorization-code-with-PKCE) flow, so it needs
a **public-client** app registration with a **Single-page application** redirect URI.
Do this once; a single registration serves both source and target.

1. **Create the registration.** Azure Portal > **Microsoft Entra ID** >
   **App registrations** > **New registration**. Name it (for example
   `DB Migration Validator`). For **Supported account types**, choose *single tenant*
   for same-tenant users, or *multitenant* if guests or other tenants sign in. Leave
   the redirect URI blank and click **Register**. Copy the **Application (client) ID**
   and **Directory (tenant) ID** from the **Overview** page — these are the two values
   you type into the connection form.
2. **Add the SPA redirect URI.** Registration > **Authentication** >
   **Add a platform** > **Single-page application** (not *Web*). Enter the exact URI
   the form shows in its read-only **SPA redirect URI** field:

   | How you run it | Redirect URI to register |
   | --- | --- |
   | Docker at `http://localhost:8000` | `http://localhost:8000/static/auth-callback.html` |
   | Vite dev server (e.g. `http://localhost:3000`) | `http://localhost:3000/auth-callback.html` |
   | Any host beyond loopback | `https://<your-host>/static/auth-callback.html` (HTTPS) |

   The scheme, host, port (`localhost` vs `127.0.0.1`), and path must match exactly.
   Do not add a client secret.
3. **Add the API permission.** Registration > **API permissions** >
   **Add a permission** > **APIs my organization uses** > search
   **Azure OSSRDBMS Database** > **Delegated permissions** > check
   **user_impersonation** > **Add permissions**.
4. **Grant consent.** If your organization requires it, click
   **Grant admin consent for &lt;tenant&gt;**. Guests or other tenants usually need
   admin consent (or a multitenant registration); otherwise each user consents at
   first sign-in.
5. **Give the identity database permissions.** Sign-in alone grants no database
   access. On the Azure Database for PostgreSQL flexible server, enable
   **Microsoft Entra authentication** and set an **Entra admin**, then connect as that
   admin and create the role for the sign-in identity:

   ```sql
   -- a user
   SELECT * FROM pgaadauth_create_principal('user@contoso.com', false, false);
   -- or a group
   SELECT * FROM pgaadauth_create_principal('DBA Group', false, true);
   ```

   Grant the schema/table privileges validation needs (read is sufficient). In the
   connection form, the **Username** must be that PostgreSQL role name, which can
   differ from the signed-in account (for example a group name).

Then, in the connection form, select **Microsoft Entra ID** > **Browser sign-in**,
paste the client and tenant IDs, confirm the displayed SPA redirect URI matches, and
click **Test source connection** or **Test target connection**. Source and target may
use different registrations. See
[desktop persistence and reruns](../documentation/desktop-persistence-and-reruns.md) for
tenant/guest rules and the optional `MV_ENTRA_CLIENT_ID`/`MV_ENTRA_TENANT_ID`
deployment defaults.
