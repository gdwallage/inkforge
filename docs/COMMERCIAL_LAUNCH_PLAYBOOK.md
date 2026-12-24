# InkForge Commercial Publishing & Launch Playbook

Reference workflow for taking InkForge titles from validated EPUB exports to repeatable commercial revenue.

## 1. Platform & Pricing Architecture
- **Amazon KDP (Primary Traffic Engine):** Dedicated erotica/romance categories at **$2.99–$12.99** (70% royalty; KDP Select requires ebook exclusivity). Because Amazon Ads are restricted for explicit erotica, cover, blurb, keywords, and series read-through drive conversion.
- **Wide Distribution (Bundles & Box Sets):** When not in KDP Select:
  - **Kobo Writing Life:** 70% royalty at $2.99 / £1.99+ with no upper price cap (ideal for multi-book bundles).
  - **Draft2Digital:** 10% cut (+ $20 one-time activation fee for new accounts) to reach Apple Books, Barnes & Noble, and libraries—certify titles against D2D's restricted-themes list.
  - **Skip Google Play** for explicit erotica.
- **Direct Sales:** Beyond the self-hosted Public Reader, use adult-friendly platforms (e.g., **Ream**, **Eden Books**) rather than standard processors that restrict explicit content.

## 2. Automated Back-Matter & Newsletter Funnel
EPUB exports compiled by `app/studio-api/app/publisher.py` inject:
- Standardized copyright, imprint, and **18+ consensual fiction disclaimer** front matter (`copyright.xhtml`).
- Back-matter CTA block (`about-author.xhtml`) supporting:
  - `reader_magnet_url` (free starter story / BookFunnel delivery)
  - `newsletter_url` ($0.99 release-day discount alerts / Substack)
  - `next_book_title` & `next_book_url`
  - `author_central_url`

Populate these keys inside each book's `outline.md` frontmatter under `front_back_matter:` or in the author's `persona.md`.

## 3. Launch-Day Velocity Checklist
- Target Amazon sub-categories where the #1 book sits around **BSR 5,000–25,000**.
- Stack launch inside a **6–24 hour velocity window**:
  - 15–30 ARC reviews live on day one (delivered via BookFunnel).
  - Subscriber newsletter blast ($0.99 release alert).
  - 3–5 author newsletter swaps.
  - Paid promo stacks (e.g., Freebooksy) to trigger category ranking and Hot New Releases.
