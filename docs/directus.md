# Publishing with Directus

[Directus](https://directus.io) is the CMS behind every NewsPilot AI site. The engine writes articles there, editors
approve them there, and the built-in website (coming next) shows what Directus has published.

## How articles get there

| Your publishing mode | What happens to an article that passed every check |
|---|---|
| **Human** (the default) | It is saved in Directus as a **draft**, and your Slack channel is told (if you use Slack). An editor reads it, ticks the checklist and publishes it. **Publishing it in Directus is the editor's approval.** |
| **Auto** (opt-in, for the site or for chosen categories) | It is published in Directus straight away, within any publishing limits you set, and marked as not reviewed by a person. |

On every pass, the worker also picks up what editors did in Directus:

- **An editor publishes a draft.** The engine records their approval and which checklist items they ticked. If they
  changed the text first, their version is saved as a new revision, and that version is the one approved.
- **Published without the full checklist.** The item is put back to draft, and the editors are told what was
  missing. Each item must be ticked: facts checked, quotes checked, images licensed, sources credited.
- **Published or edited with NewsPilot AI's own Directus account.** This is not a person's approval, so a draft is
  put back to draft. Editors must publish from their own accounts.
- **An editor corrects a live article.** The correction is saved as a revision approved by that editor.
- **A follow-up story updates a live article.** In human mode the update is saved as a Directus **content version**
  of that article (named "NewsPilot AI update"), and the live article stays as it is. An editor opens the article,
  switches to the version, reads it and **promotes** it; that is their approval of the update. In auto mode the
  update goes live straight away, labelled as not reviewed by a person.
- **An editor unpublishes, archives or deletes an article.** The engine records that too, and an editor can
  publish it again later.

## Setting it up

**The quick way:** `newspilot quickstart` does steps 1 to 3 below in one go ([local.md](local.md),
[deploy.md](deploy.md)). It asks for a Directus admin's email and password once, and never stores them.

The same, step by step:

1. **Tell the engine where Directus is:**

   ```bash
   newspilot setting set my-site directus.url https://cms.example.com
   ```

2. **Add the layout.** This command adds the collections and fields NewsPilot AI uses, plus a demo author if you
   have no authors yet. It asks for an **admin** token (in Directus: your user, bottom left, then Token,
   Generate, Save). The token is used once and not stored. Run it without `--apply` first to see what it would
   add:

   ```bash
   newspilot directus setup my-site
   ```

   ```bash
   newspilot directus setup my-site --apply
   ```

   It only ever **adds** what is missing, with one exception: it turns on **content versioning** for Articles if
   it is off, because updates to live articles are sent as versions. It never deletes anything, so it is safe to
   run on a Directus that is already in use.

3. **Create NewsPilot AI's own Directus user.** This command creates a role, a policy and a user named "NewsPilot
   AI", with only the access the engine needs, and stores the user's new token, encrypted. It asks for a Directus
   admin's email and password once, and never stores them:

   ```bash
   newspilot directus user my-site
   ```

   The access it gets, and nothing else (it can never delete, change the layout, or see users and roles):

   | Collection | Allowed |
   |---|---|
   | Articles | create, read, update |
   | Categories | create (the admin panel adds categories), read |
   | author, legal_page | read |
   | Files | create (licensed images, the logo), read |
   | Folders | create, read (one folder per site, in a Directus shared by several sites) |
   | Versions | create, read, update (updates to live articles, for an editor to promote) |

   Running it again keeps the user and replaces its token, so the old token stops working. To do this by hand
   instead, give a user exactly that access, generate a static token for it, and store it with
   `newspilot secret set my-site directus.token`.

   Never use an editor's own account. The engine tells its own changes apart from a person's by the account that
   made them.

4. **Rename the demo author.** In Directus, open **author** and change "Demo Author" to a real person, with their
   real role and bio. Until then, the engine still publishes, but it warns on each article. Add more authors the
   same way.

5. **Choose bylines.** Categories and authors are read from Directus every 15 minutes (or now, with
   `newspilot directus sync my-site`). Then:

   ```bash
   newspilot author list my-site
   ```

   ```bash
   newspilot author default my-site asha-rao
   ```

   ```bash
   newspilot category author my-site politics asha-rao
   ```

   A category without its own author uses the default. Several categories can share one author. The admin panel
   will offer the same choices.

## The layout

Four collections, the same for every site:

- **Articles:** the headline, the address (slug), the standfirst (`short_description`), the text (`content`), the
  category and author, tags, the main image with its alt text and credit, search-result title and description,
  noindex, published and updated dates, the dateline, key takeaways, key facts, corrections, sponsored and
  affiliate flags, and a redirect for merged stories. The engine adds fields of its own:
  - `sources`: the links an article was written from, so readers can see them;
  - `ai_disclosure`: what readers are told about how it was made and reviewed;
  - `review_checklist`: the boxes an editor ticks to approve;
  - `newspilot_id`: which engine article an item belongs to;
  - `featured_image_licence_url` and `featured_image_source_url`: the main image's licence and where it came from
    ([`images.md`](images.md)).
- **Categories:** the name, the slug, a description (story ideas are matched against it) and an introduction for
  the category page.
- **author:** the name, the slug, the role, a bio, a photo, experience, location, alma mater, expertise,
  credentials and previous roles. All of these must be true. Never invent an author or their credentials.
- **legal_page:** fixed pages such as About and Privacy.

Fields for one kind of story only, such as a product review score, are not part of the core layout. They belong in
plugins.

## Directus on a private network

The engine only connects to a public `https://` address. That keeps a hosted installation from being pointed at
internal machines. If you host Directus next to the engine on a private network (for example
`http://directus:8055` in Docker Compose), allow that on the engine's machine:

```bash
export NEWSPILOT_ALLOW_PRIVATE_CMS=1
```

## Directus versions and licences

Directus 12 is licensed under the Monospace Sustainable Core License. On a self-hosted Directus without a licence
key (the "Core" tier):

- **At most 3 people can sign in to the Directus app.** NewsPilot AI's own user does not count: it only uses the API.
  A newsroom with more editors needs a Directus licence, or Directus's free Open Innovation Grant if it qualifies.
- **Custom permission rules are switched off** (for example "only items where …", or a limited field list).
  NewsPilot AI's own user needs none: its role gives whole collections (see step 3 above).
- Branding works: the project name, logo, colours and the sign-in page's background and note can all be your own.

See Directus's [licensing overview](https://directus.com/docs/licensing/overview) and
[pricing](https://directus.com/pricing) for the current terms.

## A Directus shared by several sites

A hosting service can run many sites on one Directus. Each site then has a short name in the operator setting
`directus.site` (lowercase letters, digits and dashes):

- Every article, category, author and fixed page the site writes is tagged with it (a `site` field), and every read
  (by the engine and by the built-in website) is limited to it.
- The engine changes only its own site's items, and never moves an item to another site.
- Its files go in a folder of their own, `site-<name>`.
- Addresses (slugs) need to be unique only within a site: `newspilot directus setup` adds the shared layout, with the
  `site` field and without Directus's global uniqueness, when `directus.site` is set.

Editors of different sites must not share Directus accounts or roles: on a Directus without custom permission rules
(above), anyone who signs in to the app sees every site. A hosting service therefore keeps editors out of Directus,
and has them approve in its own dashboard instead, with the operator setting `directus.review` set to `outside`:

- Drafts stay in the engine. Directus receives each article only once a person has approved it, already published.
- An update to a live article (a follow-up story or a refresh) changes the live item once approved, without a
  Directus content version.

Sites without `directus.site` (every Directus of its own) work exactly as before.
