# The newsletter

A daily or weekly email of the articles your site published since the last one, for readers who signed up on your
website. It is off until you turn it on.

## Turning it on

1. **Connect your email provider** in the admin panel, under **Connections → Email (SMTP)**: the server, port,
   security (STARTTLS on port 587 is the most common), username, the address to send from, and the password. Most
   providers work: Amazon SES, Brevo, Mailgun, Postmark, Resend, Google Workspace and others. Click **Send a test
   email to me** to check it.
2. **Set up the sending domain** with your provider: SPF and DKIM records for the domain of the "send from"
   address, so newsletters are not marked as spam.
3. **Make sure the website has its domain** (Connections → Website address). Links in emails point there.
4. **Turn it on** under **Newsletter**: daily or weekly, the day, the time (by your site's time zone), and the most
   articles in one newsletter.

A sign-up form then appears in the website's footer and at `/newsletter`.

## What readers get

- **Double opt-in.** Signing up sends a confirmation email. Nothing else is sent until the reader clicks its link
  and then the button on the page it opens; the button is there so a mail scanner opening links cannot sign anyone
  up. The link works for 7 days.
- **One-click unsubscribe.** Every newsletter has an unsubscribe link and the `List-Unsubscribe` headers, so mail
  apps show their own unsubscribe button. It works even after you turn the newsletter off.
- **Only what the website shows:** articles published in Directus since the last newsletter, newest first. Drafts,
  scheduled and redirected articles are never included. Articles published without an editor's review carry the
  same "not reviewed by an editor" label as on the website.
- A day or week with no new articles sends nothing.

## For admins

The **Newsletter** page (admins only) shows:

- **The next newsletter:** when it goes out, to how many readers, and the articles it would have if it went out
  now. **Skip this one** skips it; its articles are not sent later either.
- **Readers:** confirmed, waiting to confirm and unsubscribed. **Remove** deletes an address for good (for example
  when someone asks you to). **Download the list** gives a CSV.
- **Sent newsletters:** what happened to each recent one, and how many readers it went to.

Only the email address and the sign-up, confirmation and unsubscribe times are kept. Unsubscribed addresses are kept
so they are never emailed again, until you remove them.

## How it works

The worker sends confirmation emails and newsletters on its passes (`newspilot.newsletter`):

- Each period (a day, or an ISO week) goes out at most once (`newsletter_issues`).
- Each reader is recorded as it is sent to (`newsletter_deliveries`). If the connection drops halfway, the next pass
  carries on with the readers not yet sent to. A newsletter not finished within 24 hours is marked failed.
- Links in emails carry a signed token (HMAC with a per-site key in the encrypted secret store); no token is
  stored. Sign-ups are limited to 5 per network address per 10 minutes, and the form has a hidden field that bots
  fill in.
- Email is always encrypted (STARTTLS or SSL), and only sent to a public server address. For a local test mail
  server (such as Mailpit), the operator sets `NEWSPILOT_ALLOW_PRIVATE_SMTP=1`.
