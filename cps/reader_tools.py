# SPDX-License-Identifier: GPL-3.0-or-later
"""The reading agent's entire tool surface. Every lookup runs as the requesting CWA reader."""

from datetime import date
import re
import unicodedata

from sqlalchemy import case, func, or_

from . import config, db, library_feed, logger, notebook_semantic, reader_epub, reader_epub_index, reader_recommendations, reading_activity, ub, zlibrary_catalog
from .constants import ZLIBRARY_PENDING_IDENTIFIER

log = logger.create()


def words(value):
    return list(dict.fromkeys(re.findall(r"\w{2,}", value.casefold())))[:8]


class ReaderTools:
    def __init__(self, session, catalogue, user, payload):
        self.session = session
        self.catalogue = catalogue
        self.user = user
        self.payload = payload
        self.query_catalog_scopes = set()

    def visible(self):
        return self.catalogue.session.query(db.Books).filter(
            self.catalogue.common_filters(app_session=self.session),
            ~db.Books.identifiers.any(db.Identifiers.type == ZLIBRARY_PENDING_IDENTIFIER),
        )

    def can_revisit(self, editions):
        if not editions:
            return True
        if any(needs_text for _, _, needs_text in editions) and not self.user.role_download():
            return False
        ids = {book_id for book_id, _, _ in editions}
        visible = dict(
            self.visible().with_entities(db.Books.id, db.Books.uuid).filter(db.Books.id.in_(ids)).all()
        )
        return all(visible.get(book_id) == uuid for book_id, uuid, _ in editions)

    def _book(self, book_id):
        return self.visible().filter(db.Books.id == book_id).first()

    def exact_title(self, title):
        books = self.visible().filter(func.lower(db.Books.title) == title.lower())
        return [self._card(b) for b in books.order_by(db.Books.id).limit(6)]

    def _card(self, book):
        reading = (
            self.session.query(ub.ReadBook.read_status)
            .filter_by(user_id=self.user.id, book_id=book.id)
            .scalar()
        )
        shelves = (
            self.session.query(ub.Shelf.name)
            .join(ub.BookShelf)
            .filter(ub.Shelf.user_id == self.user.id, ub.BookShelf.book_id == book.id)
        )
        giver = (
            self.session.query(ub.User.name)
            .join(ub.OwnerGrant, ub.User.id == ub.OwnerGrant.granted_by_user_id)
            .filter(ub.OwnerGrant.book_id == book.id, ub.OwnerGrant.user_id == self.user.id)
            .scalar()
        )
        return dict(
            kind="book",
            book_id=book.id,
            uuid=book.uuid,
            title=book.title[:240],
            authors=", ".join(a.name.replace("|", ",") for a in book.authors)[:240],
            tags=[t.name[:64] for t in book.tags[:8]],
            series=[s.name[:100] for s in book.series[:2]],
            languages=[l.lang_code for l in book.languages[:8]],
            formats=[d.format for d in book.data[:10]],
            status=library_feed.READ_STATUS_NAMES.get(reading, "unread"),
            shelves=[row[0][:80] for row in shelves.limit(8)],
            shared_by=giver,
        )

    def library(self, query="", shelf="", shared_by="", status="", language="", format="", concept=""):
        books = self.visible()
        if shelf:
            links = (
                self.session.query(ub.BookShelf.book_id)
                .join(ub.Shelf)
                .filter(ub.Shelf.user_id == self.user.id, func.lower(ub.Shelf.name) == shelf.lower())
            )
            books = books.filter(db.Books.id.in_([r[0] for r in links]))
        if shared_by:
            grants = (
                self.session.query(ub.OwnerGrant.book_id)
                .join(ub.User, ub.User.id == ub.OwnerGrant.granted_by_user_id)
                .filter(ub.OwnerGrant.user_id == self.user.id, func.lower(ub.User.name) == shared_by.lower())
            )
            books = books.filter(db.Books.id.in_([r[0] for r in grants]))
        if status:
            reads = self.session.query(ub.ReadBook.book_id).filter_by(user_id=self.user.id)
            if status == "unread":
                books = books.filter(
                    ~db.Books.id.in_([r[0] for r in reads.filter(ub.ReadBook.read_status.in_((1, 2)))])
                )
            else:
                ids = reads.filter_by(read_status={"finished": 1, "in_progress": 2}[status])
                books = books.filter(db.Books.id.in_([r[0] for r in ids]))
        if language:
            books = books.filter(db.Books.languages.any(db.Languages.lang_code == language.lower()))
        if format:
            books = books.filter(db.Books.data.any(db.Data.format == format.upper()))
        if query:
            patterns = [
                or_(
                    db.Books.title.contains(term, autoescape=True),
                    db.Books.authors.any(db.Authors.name.contains(term, autoescape=True)),
                    db.Books.tags.any(db.Tags.name.contains(term, autoescape=True)),
                    db.Books.series.any(db.Series.name.contains(term, autoescape=True)),
                )
                for term in words(query)
            ]
            if not patterns:
                return []
            books = books.filter(or_(*patterns)).order_by(
                sum(case((part, 1), else_=0) for part in patterns).desc()
            )
        if concept:
            from bs4 import BeautifulSoup

            candidates = []
            after = 0
            while True:
                batch = books.order_by(None).filter(db.Books.id > after).order_by(db.Books.id).limit(100).all()
                if not batch:
                    break
                for b in batch:
                    fields = [b.title, *(a.name for a in b.authors), *(t.name for t in b.tags), *(s.name for s in b.series)]
                    if b.comments and not (self.payload.get("book_id") or self.payload.get("selection")):
                        fields.append(BeautifulSoup((b.comments[0].text or "")[:16000], "html.parser").get_text(" ", strip=True))
                    candidates.append(((b.id, b.uuid), "\n".join(fields)[:4000]))
                after = batch[-1].id
            user_id = self.user.id
            self.session.rollback()
            self.catalogue.session.rollback()
            ranked = notebook_semantic.rank_texts(user_id, candidates, concept, 6)
            cards = []
            for book_id, uuid in ranked:
                book = self._book(book_id)
                if book and book.uuid == uuid:
                    cards.append(self._card(book))
            return cards
        return [self._card(b) for b in books.order_by(db.Books.timestamp.desc(), db.Books.id).limit(6)]

    def similar(self, book_id):
        ref = self._book(book_id)
        if ref is None:
            return []
        signals = [db.Books.tags.any(db.Tags.id == tag.id) for tag in ref.tags[:16]]
        signals.extend(db.Books.authors.any(db.Authors.id == author.id) for author in ref.authors[:5])
        signals.extend(db.Books.series.any(db.Series.id == series.id) for series in ref.series[:2])
        if not signals:
            return []
        ranked = (
            self.visible()
            .filter(db.Books.id != book_id, or_(*signals))
            .order_by(sum(case((match, 1), else_=0) for match in signals).desc(), db.Books.id)
        )
        return [self._card(b) for b in ranked.limit(5)]

    def book(self, book_id):
        book = self._book(book_id)
        if not book:
            return []
        card = self._card(book)
        card["publisher"] = ", ".join(p.name for p in book.publishers)[:180]
        card["year"] = book.pubdate.year if book.pubdate and book.pubdate.year > 1000 else None
        # Publisher copy can reveal events beyond a reader's chosen section.
        if book.comments and not (self.payload.get("book_id") or self.payload.get("selection")):
            from bs4 import BeautifulSoup

            markup = BeautifulSoup((book.comments[0].text or "")[:16000], "html.parser")
            for el in markup(["script", "style"]):
                el.decompose()
            card["synopsis"] = markup.get_text(" ", strip=True)[:800]
        return [card]

    def _epub(self, book_id=None):
        bound = self.payload.get("book_id")
        if not self.user.role_download() or (bound and book_id and bound != book_id):
            raise reader_epub.Unavailable("Book text is unavailable")
        book = self._book(bound or book_id or 0)
        if not book or (bound and book.uuid != self.payload.get("uuid")):
            raise reader_epub.Unavailable("Book text is unavailable")
        data = next((d for d in book.data if d.format == "EPUB"), None)
        if not data:
            raise reader_epub.Unavailable("EPUB is unavailable")
        return book, reader_epub.local_path(config.config_calibre_dir, book.path, data.name)

    def sections(self, locations=False):
        book, path = self._epub()
        stamp = reader_epub.edition_stamp(path)
        result = reader_epub.read(path, locations=locations)
        from .progress_syncing.checksums.koreader import calculate_koreader_partial_md5
        checksum = calculate_koreader_partial_md5(path) if locations else None
        if reader_epub.edition_stamp(path) != stamp:
            raise reader_epub.Unavailable("Edition changed")
        return stamp, result, checksum

    def passages(self, query="", book_id=None):
        if self.payload.get("selection"):
            return [dict(kind="selection", title="Selected passage", text=self.payload["selection"])]
        authorized = self._passage_edition(book_id)
        if not authorized:
            return []
        book, path, stamp, through = authorized
        # The final section of a finished title is available in a general library discussion.
        passages = reader_epub_index.search(path, book.uuid, stamp, through, query) if query else None
        if passages is None:
            boundary = through or len(reader_epub.read(path))
            passages = reader_epub.read(path, boundary, words(query))
        if reader_epub.edition_stamp(path) != stamp:
            return []
        return [dict(kind="passage", book_id=book.id, uuid=book.uuid, title=book.title, edition=stamp, **p) for p in passages]

    def _passage_edition(self, book_id):
        through = self.payload.get("through")
        if not through:
            if self.payload.get("book_id") or not book_id:
                return None  # The book details view has no consent to read passages.
            read = self.session.query(ub.ReadBook.read_status).filter_by(user_id=self.user.id, book_id=book_id).scalar()
            if read != ub.ReadBook.STATUS_FINISHED:
                return None
        book, path = self._epub(book_id)
        stamp = reader_epub.edition_stamp(path)
        if through and stamp != self.payload["edition"]:
            return None
        return book, path, stamp, through

    def expand_passage(self, anchor, direction):
        authorized = self._passage_edition(anchor['book_id'])
        if not authorized or self.payload.get('selection'):
            return []
        book, path, stamp, through = authorized
        if book.uuid != anchor['uuid'] or stamp != anchor['edition'] or (through and anchor['section'] > through):
            return []
        passage = reader_epub.expand(path, anchor['section'], anchor, direction)
        if not passage or reader_epub.edition_stamp(path) != stamp:
            return []
        return [dict(kind='passage', book_id=book.id, uuid=book.uuid, title=book.title, edition=stamp, **passage)]

    def notes(self, query="", limit=5, mode="hybrid", title="", author="", chapter="", favorite=None,
              start_date="", end_date=""):
        entry = ub.ReadingNotebookEntry
        rows = self.session.query(entry).filter_by(user_id=self.user.id)
        if self.payload.get("selection") or self.payload.get("book_id"):
            # A notebook entry has no authoritative mapping to a Calibre spine boundary.
            # Keep notes out of spoiler-limited discussions, unless this turn is about notes.
            if self.payload.get("scope") != "notes" and "notes" not in (self.payload.get("sources") or []):
                return [], {"status": "select_highlights_source"}
        created = func.coalesce(func.nullif(entry.annotation["datetime"].as_string(), ""), entry.modified_at)
        filtered = bool(title or author or chapter or favorite is not None or start_date or end_date)
        for field, value in ((entry.title, title), (entry.authors, author), (entry.annotation["chapter"].as_string(), chapter)):
            if value:
                rows = rows.filter(field.contains(value, autoescape=True))
        if favorite is not None:
            rows = rows.filter(entry.favorite == favorite)
        for bound in (start_date, end_date):
            if bound and date.fromisoformat(bound).isoformat() != bound:
                raise ValueError("Invalid date")
        if start_date and end_date and start_date > end_date:
            raise ValueError("Invalid date range")
        if start_date:
            rows = rows.filter(func.date(created) >= start_date)
        if end_date:
            rows = rows.filter(func.date(created) <= end_date)
        newest = rows.order_by(created.desc(), entry.id.desc())
        empty = "no_match" if filtered else "empty_notebook"
        if not query:
            found = newest.limit(limit).all()
            outcome = {"mode": "recent", "status": "found" if found else empty}
        else:
            if not rows.with_entities(entry.id).first():
                return [], {"status": empty}
            term = unicodedata.normalize("NFKC", query).casefold()
            found = [] if mode == "concept" else newest.filter(entry.search_text.contains(term, autoescape=True)).limit(limit).all()
            provider = notebook_semantic.configuration() if mode != "words" else None
            actual_mode, state = "words", None
            if mode == "concept" and not provider:
                return [], {"status": "unavailable", "semantic_search": "unavailable"}
            if provider and (mode == "concept" or len(found) < limit):
                try:
                    ranked, state = notebook_semantic.search(rows, self.user.id, provider, query, wait_for_index=True)
                except (ValueError, OSError, OverflowError) as error:
                    # Initial indexing calls the provider before search() can return a status.
                    log.warning("Reading assistant note index unavailable (%s)", type(error).__name__)
                    ranked, state = [], "unavailable"
                if not state:
                    actual_mode = "concept" if mode == "concept" else "words_and_concepts"
                    found = list({r.id: r for r in [*found, *ranked]}.values())[:limit]
            outcome = {"mode": actual_mode, "status": "found" if found else "no_match"}
            if state:
                outcome["semantic_search"] = state
                if mode == "concept":
                    outcome.update(status="unavailable", mode="concept")
        cards = [
            dict(
                kind="note",
                title=row.title,
                document=row.document,
                key=row.annotation_key,
                page=row.annotation["page"],
                date=row.annotation.get("datetime") or row.modified_at,
                chapter=row.annotation["chapter"][:160],
                text=row.annotation["text"][:1000],
                note=row.annotation["note"][:500],
            )
            for row in found
        ]
        return cards, outcome

    def activity(self, period="month"):
        report = reading_activity.activity(self.user.id, period, 1, 1, session=self.session)
        return [
            dict(
                kind="activity",
                title="Reading activity",
                period=period,
                minutes=report["seconds"] // 60,
                active_days=report["active_days"],
                pages=report["pages"],
                sessions=report["sessions"],
                books=[dict(title=r.title[:180], minutes=r.seconds // 60) for r in report["books"][:5]],
            )
        ]

    def _catalog_page(self, query, language, fmt, import_user, preferred):
        result = zlibrary_catalog.search(
            query,
            languages=(language,) if language else (),
            formats=(fmt,) if fmt else (),
            import_user=import_user,
        )
        books = result["books"]
        # A popular work can have many pages in English before its first translated edition.
        if result.get("more") and not language and preferred:
            if zlibrary_catalog.LANGUAGE_KEY.fullmatch(preferred) and not any(
                    (b.get("language") or "").casefold() == preferred for b in books):
                try:
                    translated = zlibrary_catalog.search(query, languages=(preferred,), formats=(fmt,) if fmt else (),
                                                         import_user=import_user)
                except zlibrary_catalog.CatalogError:
                    pass  # The unfiltered page already succeeded.
                else:
                    books = [b for b in translated["books"] if b not in books] + books
        return books

    def external(self, query, language="", format="epub", *, limit=20, work=None,
                 strict_language=False, strict_format=False):
        language, fmt = language.lower(), format.lower()
        if fmt not in zlibrary_catalog.SEARCH_FORMATS:
            raise ValueError("Unknown catalog format")
        if language and language not in dict(zlibrary_catalog.filter_options()["languages"]):
            raise ValueError("Unknown catalog language")
        blocked = zlibrary_catalog.import_block_reason(self.user)
        import_user = None if blocked else self.user.id
        preferred = reader_recommendations.preferred_language(self.user)
        if work and not language and (self.user.default_language or "all").lower() != "all":
            if preferred in dict(zlibrary_catalog.filter_options()["languages"]):
                language = preferred
        terms = list(dict.fromkeys((query, work["title"]))) if work else [query]
        languages = (language, "") if language and not strict_language else (language,)
        formats = (fmt,) if strict_format else (fmt, "")
        previews = []
        # Keep the language while trying convertible formats. For a known work
        # try the title alone at each stage and verify the author in the results.
        for lang in languages:
            for extension in formats:
                for term in terms:
                    try:
                        page = self._catalog_page(term, lang, extension, import_user, preferred)
                    except zlibrary_catalog.CatalogError:
                        if previews:
                            return self._catalog_cards(previews[:limit], blocked)
                        raise
                    matches = [b for b in page if not work or reader_recommendations.matches(work, b)]
                    if lang:
                        matches = [b for b in matches if reader_recommendations.language_name(b.get("language")) == lang]
                    if matches and (blocked or any(b.get("import_token") for b in matches)):
                        matches.sort(key=lambda b: not b.get("import_token"))
                        return self._catalog_cards(matches[:limit], blocked)
                    for book in matches:
                        if book not in previews:
                            previews.append(book)
        return self._catalog_cards(previews[:limit], blocked)

    @staticmethod
    def _catalog_cards(books, blocked):
        return [
            dict(
                kind="external", import_block=blocked, description=(b.get("description") or "")[:1000],
                **{
                    k: b[k]
                    for k in ("title", "author", "format", "language", "year", "publisher", "pages", "size", "isbn", "series", "import_token")
                    if k in b
                },
            )
            for b in books
        ]
