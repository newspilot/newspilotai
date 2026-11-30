# Images

Every article gets a main image, and every image the engine uses has a licence that allows it, or comes from an
outlet the site owner approved. Where each image came from is stored. **Crediting an image is not the same as
licensing it**, so photos from ordinary news sites, Google Images and similar are never used.

## Where photos come from

The worker's `images` step runs for each article that passed its checks, before it is sent to Directus. It tries
these sources in order:

1. **The article's reference pages** (the sources it was researched from), only when:
   - the page declares an **open licence** that a machine can read (Creative Commons BY, BY-SA, CC0 or a
     public-domain mark), in a `rel="license"` link, a licence meta tag or the page's structured data; or
   - the site owner marked the outlet as a **press outlet**: a company's or public body's newsroom whose images are
     meant for the press. This is the owner's decision, recorded as such, not a checked licence:

     ```bash
     newspilot outlet press my-site newsroom.example.com on
     ```

   Most news photos are copyrighted (often by agencies), so most reference images are skipped, by design. Outlets
   set to `link_only` or `block` are never fetched.
2. **Wikimedia Commons:** the licence comes from each file's own metadata.
3. **Openverse:** openly licensed images from many collections.

**Accepted licences:** CC0, public domain, CC BY and CC BY-SA, any version. Never non-commercial (NC),
no-derivatives (ND), "fair use" or anything unclear.

**Size and format:** a photo must be a PNG, JPEG or WebP image at least 800 pixels wide, read from the file itself.

**Choosing:**
- Search terms come from a small model (`models.image_brief`). If it is unavailable, the headline is used.
- A vision model (`models.image_check`) looks at each candidate and rejects one that does not show the story's
  subject, or that is an advert or mostly text. If the check cannot run, the photo is used anyway (fail open). That
  is recorded on the image.

## When no photo is found

The article gets an **AI illustration**:
- in a flat, simple style, never photorealistic;
- with no people, faces, text, logos, or anything pretending to show the actual event;
- checked by the vision model for people, text and logos, with one more try if it fails.

Each illustration is labelled:
- **inside the file**, with IPTC DigitalSourceType `trainedAlgorithmicMedia`, the label search engines read;
- **to readers**, with the credit "AI-generated illustration" under the image.

If no illustration can be made either, the article still goes out without an image. Articles are never held back
for an image: they go to Directus once the first image search has run, or after 30 minutes at most.

## Backfill

Real photos often appear later, once press images or other coverage are published. For an article with an
illustration or no image, the worker searches again about **1, 3, 12, 24 and 48 hours** after its first search (the
earlier bots' schedule), for up to 14 days. A licensed photo found later replaces the illustration, in Directus too.
An article with no image at all gets an illustration at the next search if no photo is found.

**An image an editor chose in Directus is never replaced.**

## What is recorded

For each image, `article_images` stores:
- its origin (reference, press, wikimedia, openverse or ai);
- the page it came from and the file's address;
- its creator, licence and licence address;
- the credit shown to readers, and its alt text;
- its size and checksum;
- the vision check's result;
- the Directus file it became.

Earlier images are kept, marked "replaced".

In Directus, the article's `featured_image_credit`, `featured_image_licence_url` and `featured_image_source_url`
are set. The file's description also carries the credit and licence. The built-in website shows the credit under
the image, linked to its source, with a link to the licence.
