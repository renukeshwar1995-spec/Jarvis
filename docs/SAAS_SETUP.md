# Jarvis as a product: setup guide

Jarvis ships as a Windows installer. Your users install it, click **Connect Microsoft 365**, sign in, and they're done.
They don't have to edit a `.env` file, install Python or bring an API key.

```
 User's PC                                             Your Azure subscription
┌─────────────────────────────────────┐               ┌───────────────────────────────┐
│ Jarvis.exe (local server + window)  │  user token   │ Jarvis Gateway                │   provider keys
│  • mail/calendar/Teams via Graph ───┼──► Microsoft  │  • checks the Microsoft token │──► Anthropic (Claude)
│  • all AI requests ─────────────────┼──────────────►│  • picks the model (alias)    │──► OpenAI
│  • data in %LOCALAPPDATA%\Jarvis    │               │  • per-user limits + usage    │──► Azure OpenAI
└─────────────────────────────────────┘               └───────────────────────────────┘
```

- **Personal data stays on the user's PC.** Mail and calendar go directly between the PC and Microsoft Graph.
- **The gateway is the single point for LLM access.** Provider keys, the choice of model, limits and usage logs all
  live there. To switch every user to another model, edit `gateway/models.yaml` and redeploy the gateway. No app
  update is needed.
- **One Microsoft sign-in covers both.** It gives the app a Graph token for the user's data and a separate token for
  the gateway. The gateway never receives the Graph token.

You need to do these steps once, in this order.

---

## 1. Register the Jarvis app in Microsoft Entra ID (about 10 minutes)

Use https://entra.microsoft.com → **App registrations** → **New registration**.

1. **Name:** `Jarvis`.
2. **Supported account types:** *Accounts in any organizational directory and personal Microsoft accounts*.
3. **Redirect URI:** platform **Public client/native (mobile & desktop)**, URI `http://localhost/auth/callback`.
   Any port on localhost then works, which matters because the app picks a free port from 8081 up.
4. Click **Register** and copy the **Application (client) ID**.
5. **Manifest:** set `"requestedAccessTokenVersion": 2` (in older manifests it's called
   `"accessTokenAcceptedVersion"`). Personal accounts need this. Save.
6. **Expose an API:**
   - set the Application ID URI to `api://<client id>` (the default);
   - **Add a scope** named `access_as_user`, with *Admins and users* can consent, display name
     "Use Jarvis AI" and description "Lets Jarvis send your requests to the Jarvis AI service".
7. **Authentication:** under *Advanced settings*, set **Allow public client flows** to *No*. It isn't needed.
8. **API permissions:** add these Microsoft Graph *delegated* permissions. Jarvis requests them at sign-in anyway, but
   listing them here makes the consent screen clearer.
   `User.Read, Mail.ReadWrite, Mail.Send, Calendars.ReadWrite, Files.Read.All, User.ReadBasic.All, Chat.ReadWrite, Sites.Read.All`
   - Personal accounts only get the first five. Microsoft doesn't offer Teams chat or SharePoint permissions for them.
9. **Branding & properties → Publisher verification.** For users at other companies this is the step that matters
   most. Many organisations block users from consenting to apps from *unverified* publishers. Verifying requires a
   Microsoft Partner Network ID (it's free). Until you're verified, each organisation's IT admin can approve Jarvis
   for everyone at once using this link:
   `https://login.microsoftonline.com/organizations/adminconsent?client_id=<client id>`.

## 2. Deploy the Jarvis Gateway to Azure Container Apps (about 15 minutes)

You need the Azure CLI (`winget install Microsoft.AzureCLI`), then run `az login`. Run the following from the
repository root. Replace `<...>` with your own values; the registry name must be globally unique and lowercase.

```powershell
$rg = "jarvis-rg"; $loc = "eastus"; $acr = "<yourjarvisregistry>"
az group create -n $rg -l $loc
az acr create -n $acr -g $rg --sku Basic
az acr build -r $acr -t jarvis-gateway:1 -f gateway/Dockerfile .
az containerapp env create -n jarvis-env -g $rg -l $loc
az containerapp create -n jarvis-gateway -g $rg --environment jarvis-env `
  --image "$acr.azurecr.io/jarvis-gateway:1" --registry-server "$acr.azurecr.io" `
  --target-port 8080 --ingress external --min-replicas 1 --max-replicas 1 `
  --secrets anthropic-key=<ANTHROPIC_API_KEY> openai-key=<OPENAI_API_KEY> azure-openai-key=<AZURE_OPENAI_API_KEY> `
  --env-vars GATEWAY_CLIENT_ID=<client id> `
             ANTHROPIC_API_KEY=secretref:anthropic-key OPENAI_API_KEY=secretref:openai-key `
             AZURE_OPENAI_ENDPOINT=https://<resource>.openai.azure.com AZURE_OPENAI_API_KEY=secretref:azure-openai-key `
             DAILY_TOKEN_LIMIT=300000 REQUESTS_PER_MINUTE=30
az containerapp show -n jarvis-gateway -g $rg --query properties.configuration.ingress.fqdn -o tsv
```

- Leave out a provider's secret and env vars if you don't use that provider. The gateway only offers aliases whose
  provider has a key.
- Check it works by opening `https://<fqdn>/health`. It should show `"auth": "entra"` and the models you can serve.
- **Upgrades:** run `az acr build ... -t jarvis-gateway:2 ...`, then
  `az containerapp update -n jarvis-gateway -g $rg --image "$acr.azurecr.io/jarvis-gateway:2"`.
- **Usage counters** are kept in a SQLite file inside the container, so they reset when the gateway restarts or is
  redeployed. That's fine for launch. When you need durable usage records or more than one replica, move
  `gateway/usage.py` to Azure Database for PostgreSQL.

### Gateway settings

| Variable | Meaning |
|---|---|
| `GATEWAY_CLIENT_ID` | The Entra app's client ID. Tokens must be issued for it. |
| `ALLOWED_TENANTS` | Optional comma-separated tenant IDs. Use it to limit Jarvis to specific organisations, for example paying customers. |
| `DAILY_TOKEN_LIMIT`, `REQUESTS_PER_MINUTE`, `MAX_OUTPUT_TOKENS` | Per-user limits. `0` means no limit. |
| `GATEWAY_DEV_KEYS` | Static test keys. **Never set this in production.** |

### Models (`gateway/models.yaml`)

The app always asks for `jarvis-default`. That alias currently points to **Claude Opus 5.5** at `effort: medium`.

- For Claude models, the gateway sends requests with Anthropic's server-side refusal fallback turned on. If a request
  is declined for safety reasons, the API retries it on a fallback model within the same call.
- To make OpenAI or Azure OpenAI the default instead, point `jarvis-default` at `provider: openai` or
  `provider: azure_openai`.

## 3. Put the IDs into the app and build the installer

1. Edit `jarvis_config.json` in the repository root:
   ```json
   "JARVIS_CLIENT_ID": "<client id>",
   "JARVIS_GATEWAY_URL": "https://<fqdn>"
   ```
   These aren't secrets: client IDs and URLs are public identifiers. Every user gets them with the installer.
2. Install Inno Setup once:
   ```powershell
   winget install JRSoftware.InnoSetup
   ```
3. Build:
   ```powershell
   powershell -ExecutionPolicy Bypass -File desktop\build.ps1 -Version 1.0.0
   ```
   The output is `dist\installer\JarvisSetup-1.0.0.exe`. That's the file you give to users.
   - It installs for the current user only, with no administrator rights needed, and adds a Start-menu shortcut.
   - Starting Jarvis opens it in its own window. Closing the window stops it.

## 4. Before you distribute it widely

- **Code signing.** Unsigned installers trigger Windows SmartScreen's "Windows protected your PC" warning. Buy an OV
  or EV code-signing certificate, or use Azure Trusted Signing. Then sign `dist\Jarvis\Jarvis.exe` and the
  installer with `signtool sign /fd SHA256 /tr http://timestamp.digicert.com /td SHA256 ...`.
- **Publisher verification** (step 1.9), so that users at other companies can sign in.
- **Privacy policy and terms URLs** in the Entra app's *Branding* page. These are needed for verification and shown
  on the consent screen.

## Developing from source

Nothing changes for development. `python run_local.py` still works with `.env`:

- **Your own provider key:** set `LLM_API_KEY` (and `LLM_BASE_URL`). When `LLM_API_KEY` is set, the app calls the
  provider directly instead of the gateway.
- **The real sign-in flow:** set `JARVIS_CLIENT_ID` and `JARVIS_GATEWAY_URL` in `.env`.
- **A local gateway:**
  ```powershell
  python -m uvicorn gateway.main:app --port 8790
  ```
  Run it with `GATEWAY_DEV_KEYS=dev-key` and a provider key. Then point the app at it with `LLM_BASE_URL=http://127.0.0.1:8790/v1`,
  `LLM_API_KEY=dev-key` and `LLM_CHAT_FAMILY=jarvis-default`.
- **Tests:**
  ```powershell
  python -m pytest -q
  ```
  This covers both the app and `gateway/tests`.
- **The built app without a window** (for smoke tests): run `dist\Jarvis\Jarvis.exe` with `JARVIS_NO_WINDOW=1`.
