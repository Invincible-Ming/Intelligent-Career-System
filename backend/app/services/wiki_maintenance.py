"""Conservative repairs for existing Wiki pages and their public evidence."""
from __future__ import annotations

import re

from sqlalchemy import select

from app.core.models import Document, DocumentParse, PublicWikiLog, PublicWikiPage
from app.services import wiki_compile_queue
from app.services.document_access import public_document_clause
from app.services.public_wiki import (
    _WIKI_LINK_RE,
    _paragraphs,
    _title_groups,
    _visible_page,
    normalize_slug,
    normalize_wiki_references,
    recover_literal_evidence,
    wiki_title_key,
)


def _merge_verified_paragraphs(main, duplicates, raw):
    """Keep the main article and append distinct paragraphs with literal evidence."""
    content = main.content_md.strip()
    locations = {block: index for index, block in enumerate(_paragraphs(content), 1)}
    paragraph_count = len(_paragraphs(content))
    evidence = list(main.paragraph_sources or [])
    seen = {(item['paragraph_index'], item['document_id'], item['quote']) for item in evidence}
    supplements = []
    for page in duplicates:
        blocks = _paragraphs(page.content_md)
        for original in page.paragraph_sources or []:
            index, doc, quote = original['paragraph_index'], original['document_id'], original['quote']
            if (not 1 <= index <= len(blocks) or doc not in page.source_doc_ids
                    or len(quote.strip()) < 12 or quote not in raw.get(doc, '')):
                continue
            block = blocks[index - 1]
            if block not in locations:
                if block.startswith('#') or block.count('```') % 2:
                    continue
                supplements.append(block)
                locations[block] = paragraph_count + 1 + len(supplements)
            new_index = locations[block]
            key = (new_index, doc, quote)
            if key not in seen:
                evidence.append({**original, 'paragraph_index': new_index})
                seen.add(key)
    if supplements:
        content += '\n\n## 已核验的补充内容\n\n' + '\n\n'.join(supplements)
    return content, evidence


def _auto_link_targets(visible_rows, redirects):
    """Resolve unambiguous case/separator/title variants of missing link targets."""
    by_norm = {}
    by_compact = {}
    by_title = {}
    visible_slugs = set()
    for page in visible_rows:
        visible_slugs.add(page.slug)
        by_norm.setdefault(normalize_slug(page.slug), set()).add(page.slug)
        by_compact.setdefault(re.sub(r"[-_]+", "", page.slug.casefold()), set()).add(page.slug)
        by_title.setdefault(wiki_title_key(page.title), set()).add(page.slug)

    resolved = {}
    for page in visible_rows:
        candidates = list(page.links or []) + [
            match.group(1) or match.group(2) or "" for match in _WIKI_LINK_RE.finditer(page.content_md or "")
        ]
        for raw_target in candidates:
            token = str(raw_target or "").strip()
            if not token or token in visible_slugs or token in redirects or token in resolved:
                continue
            for lookup, key in (
                (by_norm, normalize_slug(token)),
                (by_compact, re.sub(r"[-_]+", "", token.casefold())),
                (by_title, wiki_title_key(token)),
            ):
                matches = lookup.get(key, set())
                if len(matches) == 1:
                    target = next(iter(matches))
                    if target != page.slug:
                        resolved[token] = target
                    break
    return resolved


def _recover_literal_evidence(page, raw):
    if page.paragraph_sources:
        return []
    return recover_literal_evidence(page.content_md, page.source_doc_ids or [], raw)


async def repair_catalog(session, *, merges=None, link_targets=(), actor_id=None, merge_duplicates=True):
    """Apply reviewed same-title merges and known link corrections in one transaction."""
    await wiki_compile_queue.lock_catalog(session)
    source_rows = (await session.execute(
        select(Document.id, DocumentParse.text).outerjoin(DocumentParse, DocumentParse.document_id == Document.id)
        .where(public_document_clause()).order_by(Document.id).with_for_update(of=Document),
    )).all()
    raw = {str(doc_id): body or '' for doc_id, body in source_rows}
    rows = (await session.scalars(select(PublicWikiPage).order_by(PublicWikiPage.slug).with_for_update())).all()
    pages = {page.slug: page for page in rows}
    if merges is None:
        visible_rows = [page for page in rows if _visible_page(page, raw)]
        merges = (
            {slugs[0]: slugs[1:] for slugs in _title_groups(visible_rows).values() if len(slugs) > 1}
            if merge_duplicates
            else {}
        )
    link_targets = dict(link_targets or {})
    changes, aliases = set(), {}
    summaries = []
    for primary, secondary_slugs in merges.items():
        if primary not in pages or any(slug not in pages for slug in secondary_slugs):
            raise ValueError('所选词条不存在或已变化，无法安全合并')
        main = pages[primary]
        duplicates = [
            pages[slug] for slug in dict.fromkeys(secondary_slugs)
            if slug != primary and pages[slug].redirect_slug != primary
        ]
        if not duplicates:
            continue
        if not _visible_page(main, raw) or any(not _visible_page(page, raw) or
                wiki_title_key(page.title) != wiki_title_key(main.title) for page in duplicates):
            raise ValueError('所选词条已变化，无法安全合并')
        main.content_md, main.paragraph_sources = _merge_verified_paragraphs(main, duplicates, raw)
        main.source_doc_ids = list(dict.fromkeys([*main.source_doc_ids, *(
            source for page in duplicates for source in page.source_doc_ids
        )]))
        main.links = list(dict.fromkeys([*(main.links or []), *(
            link for page in duplicates for link in (page.links or [])
        )]))
        main.contradictions = list(dict.fromkeys([*(main.contradictions or []), *(
            note for page in duplicates for note in (page.contradictions or [])
        )]))
        for page in duplicates:
            page.redirect_slug = primary
            aliases[page.slug] = primary
        changes.add(primary)
        summaries.append({'primary': primary, 'aliases': [page.slug for page in duplicates],
                          'sources': len(main.source_doc_ids), 'paragraph_evidence': len(main.paragraph_sources)})

    redirects = {page.slug: page.redirect_slug for page in rows if page.redirect_slug}
    visible_rows = [page for page in rows if _visible_page(page, raw)]
    auto_links = _auto_link_targets(visible_rows, {**redirects, **aliases})
    link_targets = {
        old: target for old, target in {**auto_links, **link_targets}.items()
        if old not in pages and target in pages and _visible_page(pages[target], raw)
    }
    redirects.update(link_targets)
    redirects.update(aliases)
    for old_slug in redirects:
        target = redirects[old_slug]
        seen = {old_slug}
        while target in redirects and target not in seen:
            seen.add(target)
            target = redirects[target]
        redirects[old_slug] = target
    valid_targets = {page.slug for page in visible_rows}
    repaired_links = 0
    unwrapped_links = 0
    restored_evidence = []
    for page in rows:
        if page.redirect_slug in aliases:
            page.redirect_slug = aliases[page.redirect_slug]
        if not _visible_page(page, raw):
            continue
        raw_targets = set(page.links or []) | {
            match.group(1) or match.group(2) or "" for match in _WIKI_LINK_RE.finditer(page.content_md or "")
        }
        repaired_links += len(raw_targets & link_targets.keys())
        body, links, removed = normalize_wiki_references(
            page.content_md, page.links, self_slug=page.slug,
            visible_slugs=valid_targets, redirects=redirects,
        )
        unwrapped_links += removed
        if body != page.content_md or links != page.links:
            page.content_md, page.links = body, links
            changes.add(page.slug)
        evidence = _recover_literal_evidence(page, raw)
        if evidence:
            page.paragraph_sources = evidence
            changes.add(page.slug)
            restored_evidence.append(page.slug)

    for slug in changes:
        pages[slug].version += 1
        pages[slug].compiled_by = actor_id
    if changes:
        session.add(PublicWikiLog(
            action='merge' if summaries else 'repair',
            summary=f'合并 {len(summaries)} 组同名词条，修复 {repaired_links} 处断链，解除 {unwrapped_links} 处无目标引用，补全 {len(restored_evidence)} 篇段落证据',
            affected_slugs=sorted(changes), actor_id=actor_id,
            details={'merges': summaries, 'link_targets': link_targets, 'unwrapped_links': unwrapped_links,
                     'restored_evidence': restored_evidence},
        ))
    await session.flush()
    return {'merges': summaries, 'repaired_links': repaired_links, 'unwrapped_links': unwrapped_links,
            'restored_evidence': restored_evidence}
