# Approving story ideas in Slack

The worker posts each shortlisted story idea to your site's Slack channel. Every message shows the headline, a
link to the source, the score with its reason, a menu of your site's own categories (starting on the suggested
one), and three buttons:

| Button | What it does |
|---|---|
| **Approve** | The idea goes on to research, drafting and the quality check. |
| **Urgent** | The same as Approve, but it is researched and drafted before the other approved ideas. It goes through exactly the same checks. |
| **Reject** | The idea is dropped. |

After someone clicks, the message is deleted and only that person sees a short confirmation. Anyone in the
channel can decide; who decided, and when, is recorded. If two people click at nearly the same time, the first
click counts and the second person is told who already decided.

Approving an idea is not approving the article: in the default "human" publishing mode an editor still approves
the final text (see [`architecture.md`](architecture.md)).

## Setting it up

Slack has to reach your installation to deliver button clicks, so you need the web process running at a public
HTTPS address:

```bash
newspilot serve            # listens on port 8000; put it behind your host's HTTPS (on Coolify: give it a domain)
```

Then, for each site:

1. **Create the Slack app.** Go to <https://api.slack.com/apps>, choose **Create New App**, then **From a
   manifest**, pick your workspace and paste the manifest below. Replace `YOUR-ADDRESS` with your web address and
   `YOUR-SITE` with the site's slug.
2. **Install it.** Under **Install App**, install it to your workspace and copy the **Bot User OAuth Token** (it
   starts with `xoxb-`).
3. **Copy the signing secret** from **Basic Information**, under **App Credentials**.
4. **Store both as secrets.** Each command asks for the value, so it never appears in your shell history:

   ```bash
   newspilot secret set my-site slack.bot_token
   ```

   ```bash
   newspilot secret set my-site slack.signing_secret
   ```

5. **Choose the channel.** In Slack, invite the app to the channel (type `/invite` in the channel and choose
   NewsPilot AI). Open the channel's details: its ID, such as `C0123ABCDEF`, is at the bottom. Then:

   ```bash
   newspilot setting set my-site slack.channel C0123ABCDEF
   ```

6. **Check it.** This posts a short message to the channel:

   ```bash
   newspilot slack test my-site
   ```

From then on, the worker posts new story ideas on each pass, up to 20 at a time.

### The app manifest

```yaml
display_information:
  name: NewsPilot AI
  description: Story ideas for your editors to approve
features:
  bot_user:
    display_name: NewsPilot AI
    always_online: false
oauth_config:
  scopes:
    bot:
      - chat:write
settings:
  interactivity:
    is_enabled: true
    request_url: https://YOUR-ADDRESS/slack/YOUR-SITE/interactions
  org_deploy_enabled: false
  socket_mode_enabled: false
  token_rotation_enabled: false
```

The app needs one permission, `chat:write`: posting in the channels it was invited to, and deleting its own
messages. It cannot read your channels.

**Several sites:** a Slack app has one address for button clicks, so each site needs its own app, even when the
sites share a workspace.

## If something goes wrong

The worker's last-run note (and `newspilot worker once my-site`) explains Slack errors in plain words:

- **"the Slack app is not in the channel"**: invite it to the channel.
- **"Slack cannot find the channel"**: check the ID in `slack.channel` (it is not the channel's name).
- **"Slack rejected the site's slack.bot_token"**: the token was revoked or the app was removed. The engine stops
  using it until you store a new one with `newspilot secret set`.
- **Buttons do nothing**: check that `newspilot serve` is reachable at the address in the manifest, and that
  `slack.signing_secret` is set. Without a signing secret, every click is refused.

## Safety

- Every click is checked against the site's signing secret and must be less than five minutes old, so a click
  cannot be forged or replayed.
- Only clicks in the site's own channel count. A message forwarded elsewhere cannot be used to decide.
- Text from sources is escaped before it is posted, so a headline cannot mention `@channel` or hide a link.
- The bot token and the signing secret are stored encrypted, like every other secret.
