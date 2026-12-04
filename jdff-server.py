#!/usr/bin/env python3
import argparse
import concurrent.futures
import hashlib
import html
import http.server
import json
import mimetypes
import os
import posixpath
import re
import shutil
import socketserver
import sqlite3
import subprocess
import sys
import threading
import time
import urllib.parse
import xml.etree.ElementTree as ET
import zipfile

REPO_DIRS = [
    os.path.expanduser("~/.ivy2/cache"),
    os.path.expanduser("~/.ivy2/local"),
    os.path.expanduser("~/.m2/repository"),
]

IGNORED_HTML = {
    "index.html", "overview-summary.html", "overview-tree.html",
    "package-summary.html", "package-tree.html", "package-frame.html",
    "package-use.html", "allclasses-frame.html", "allclasses-noframe.html",
    "allclasses-index.html", "allpackages-index.html", "constant-values.html",
    "deprecated-list.html", "help-doc.html", "index-all.html",
    "serialized-form.html", "overview-frame.html"
}


def shorten_path(p: str) -> str:
    for prefix in ("/.ivy2/cache/", "/.ivy2/local/", "/.m2/repository/"):
        idx = p.find(prefix)
        if idx != -1:
            return p[idx + len(prefix):]
    return p


# ---------------------------------------------------------------------------
# 1. SQLite Cache Initialization
# ---------------------------------------------------------------------------
def init_db(db_path: str, rebuild: bool) -> sqlite3.Connection:
    os.makedirs(os.path.dirname(db_path), exist_ok=True)
    if rebuild and os.path.exists(db_path):
        os.remove(db_path)

    conn = sqlite3.connect(db_path, check_same_thread=False)
    conn.execute("PRAGMA journal_mode=WAL;")
    conn.execute("PRAGMA synchronous=NORMAL;")
    conn.executescript(
        """
        CREATE TABLE IF NOT EXISTS jars (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            path TEXT UNIQUE NOT NULL,
            short_path TEXT NOT NULL,
            mtime REAL NOT NULL,
            size INTEGER NOT NULL
        );
        CREATE TABLE IF NOT EXISTS classes (
            jar_id INTEGER NOT NULL,
            fqcn TEXT NOT NULL,
            simple_name TEXT NOT NULL,
            inner_path TEXT NOT NULL,
            FOREIGN KEY(jar_id) REFERENCES jars(id) ON DELETE CASCADE
        );
        CREATE TABLE IF NOT EXISTS members (
            jar_id INTEGER NOT NULL,
            fqcn TEXT NOT NULL,
            member_name TEXT NOT NULL,
            href TEXT NOT NULL,
            FOREIGN KEY(jar_id) REFERENCES jars(id) ON DELETE CASCADE
        );
        CREATE TABLE IF NOT EXISTS pom_snapshots (
            pom_key TEXT PRIMARY KEY,
            chain_fingerprint TEXT NOT NULL,
            source TEXT NOT NULL,
            deps_json TEXT NOT NULL
        );
        CREATE INDEX IF NOT EXISTS idx_classes_simple ON classes(simple_name COLLATE NOCASE);
        CREATE INDEX IF NOT EXISTS idx_classes_fqcn ON classes(fqcn COLLATE NOCASE);
        CREATE INDEX IF NOT EXISTS idx_classes_jar ON classes(jar_id);
        CREATE INDEX IF NOT EXISTS idx_members_name ON members(member_name COLLATE NOCASE);
        CREATE INDEX IF NOT EXISTS idx_members_fqcn ON members(fqcn COLLATE NOCASE);
        CREATE INDEX IF NOT EXISTS idx_members_jar ON members(jar_id);
        """
    )
    conn.execute("PRAGMA foreign_keys=ON;")
    return conn


# ---------------------------------------------------------------------------
# 2. Multi-Module Maven Resolution & --fetch Javadoc Downloader
# ---------------------------------------------------------------------------
def collect_pom_chain(module_pom: str, root_pom: str) -> list[str]:
    if not module_pom or not os.path.isfile(module_pom):
        return []
    abs_mod = os.path.abspath(module_pom)
    abs_root = os.path.abspath(root_pom) if root_pom and os.path.isfile(root_pom) else abs_mod

    chain = [abs_mod]
    cur_dir = os.path.dirname(abs_mod)
    root_dir = os.path.dirname(abs_root)

    while cur_dir != root_dir:
        parent_dir = os.path.dirname(cur_dir)
        if parent_dir == cur_dir:
            break
        candidate = os.path.join(parent_dir, "pom.xml")
        if os.path.isfile(candidate):
            chain.append(candidate)
        cur_dir = parent_dir

    if abs_root not in chain and os.path.isfile(abs_root):
        chain.append(abs_root)
    return chain


def compute_chain_fingerprint(pom_chain: list[str]) -> str:
    h = hashlib.sha256()
    for p in pom_chain:
        try:
            st = os.stat(p)
            h.update(f"{p}:{st.st_mtime}:{st.st_size}\n".encode("utf-8"))
        except OSError:
            h.update(f"{p}:missing\n".encode("utf-8"))
    return h.hexdigest()


def find_mvn_executable(module_pom: str, root_pom: str) -> str | None:
    """Prefer ./mvnw in root or module directory before falling back to system mvn."""
    for pom in (root_pom, module_pom):
        if pom:
            mvnw = os.path.join(os.path.dirname(os.path.abspath(pom)), "mvnw")
            if os.path.isfile(mvnw) and os.access(mvnw, os.X_OK):
                return mvnw
    return shutil.which("mvn")


def fetch_javadocs_via_mvn(module_pom: str, root_pom: str) -> bool:
    """Run `mvn dependency:resolve -Dclassifier=javadoc` to download missing Javadoc JARs."""
    if not module_pom or not os.path.isfile(module_pom):
        print("No pom.xml found in current or parent directories; cannot run --fetch.", file=sys.stderr)
        return False

    mvn_bin = find_mvn_executable(module_pom, root_pom)
    if not mvn_bin:
        print("Error: Neither ./mvnw nor mvn was found on PATH.", file=sys.stderr)
        return False

    abs_mod = os.path.abspath(module_pom)
    abs_root = os.path.abspath(root_pom) if root_pom else abs_mod
    is_multimodule = abs_root != abs_mod and os.path.isfile(abs_root)

    if is_multimodule:
        work_dir = os.path.dirname(abs_root)
        rel_mod = os.path.relpath(os.path.dirname(abs_mod), work_dir)
        cmd = [
            mvn_bin, "-B",
            "-f", abs_root,
            "-pl", rel_mod,
            "org.apache.maven.plugins:maven-dependency-plugin:resolve",
            "-Dclassifier=javadoc",
            "-DincludeScope=test",
        ]
    else:
        work_dir = os.path.dirname(abs_mod)
        cmd = [
            mvn_bin, "-B",
            "-f", abs_mod,
            "org.apache.maven.plugins:maven-dependency-plugin:resolve",
            "-Dclassifier=javadoc",
            "-DincludeScope=test",
        ]

    print(f"Downloading missing Javadoc JARs via: {' '.join(cmd)}")
    try:
        proc = subprocess.run(cmd, cwd=work_dir, text=True, timeout=180)
        return proc.returncode == 0
    except Exception as exc:
        print(f"Maven --fetch failed: {exc}", file=sys.stderr)
        return False


def parse_mvn_output(stdout: str) -> list[tuple[str, str, str]]:
    gav_re = re.compile(
        r"^\s*(?:\[INFO\]\s*)?([A-Za-z0-9_.-]+):([A-Za-z0-9_.-]+):[A-Za-z0-9_.-]+:(?:[A-Za-z0-9_.-]+:)?([0-9A-Za-z_.-]+):[a-z]+\b"
    )
    deps: list[tuple[str, str, str]] = []
    seen = set()
    for line in stdout.splitlines():
        m = gav_re.match(line)
        if m:
            gid, aid, ver = m.group(1), m.group(2), m.group(3)
            if (gid, aid, ver) not in seen:
                seen.add((gid, aid, ver))
                deps.append((gid, aid, ver))
    return deps


def resolve_via_mvn(module_pom: str, root_pom: str) -> tuple[list[tuple[str, str, str]], str]:
    mvn_bin = find_mvn_executable(module_pom, root_pom)
    if not mvn_bin:
        return [], ""

    abs_mod = os.path.abspath(module_pom)
    abs_root = os.path.abspath(root_pom) if root_pom else abs_mod
    is_multimodule = abs_root != abs_mod and os.path.isfile(abs_root)

    if is_multimodule:
        work_dir = os.path.dirname(abs_root)
        rel_mod = os.path.relpath(os.path.dirname(abs_mod), work_dir)
        base_cmd = [
            mvn_bin, "-B", "-q",
            "-f", abs_root,
            "-pl", rel_mod,
            "org.apache.maven.plugins:maven-dependency-plugin:list",
            "-DoutputAbsoluteArtifactFilename=false",
            "-DexcludeTransitive=false",
        ]
        label = f"mvn -f {os.path.basename(abs_root)} -pl {rel_mod} dependency:list"
    else:
        work_dir = os.path.dirname(abs_mod)
        base_cmd = [
            mvn_bin, "-B", "-q",
            "-f", abs_mod,
            "org.apache.maven.plugins:maven-dependency-plugin:list",
            "-DoutputAbsoluteArtifactFilename=false",
            "-DexcludeTransitive=false",
        ]
        label = "mvn dependency:list"

    try:
        proc = subprocess.run(
            base_cmd[:3] + ["-o"] + base_cmd[3:],
            cwd=work_dir,
            capture_output=True,
            text=True,
            timeout=30,
        )
        if proc.returncode == 0:
            deps = parse_mvn_output(proc.stdout)
            if deps:
                return deps, label
    except Exception:
        pass

    try:
        proc = subprocess.run(
            base_cmd,
            cwd=work_dir,
            capture_output=True,
            text=True,
            timeout=50,
        )
        if proc.returncode == 0:
            deps = parse_mvn_output(proc.stdout)
            if deps:
                return deps, label
    except Exception:
        pass

    if is_multimodule:
        try:
            direct_cmd = [
                mvn_bin, "-B", "-q", "-o",
                "-f", abs_mod,
                "org.apache.maven.plugins:maven-dependency-plugin:list",
                "-DoutputAbsoluteArtifactFilename=false",
                "-DexcludeTransitive=false",
            ]
            proc = subprocess.run(
                direct_cmd,
                cwd=os.path.dirname(abs_mod),
                capture_output=True,
                text=True,
                timeout=30,
            )
            if proc.returncode == 0:
                deps = parse_mvn_output(proc.stdout)
                if deps:
                    return deps, "mvn dependency:list (module)"
        except Exception:
            pass

    return [], ""


def parse_pom_chain_fallback(pom_chain: list[str]) -> list[tuple[str, str, str]]:
    props: dict[str, str] = {}
    managed_versions: dict[tuple[str, str], str] = {}
    raw_deps: list[tuple[str, str, str]] = []

    for pom_file in reversed(pom_chain):
        try:
            root = ET.parse(pom_file).getroot()
        except Exception:
            continue

        for elem in root.iter():
            if "}" in elem.tag:
                elem.tag = elem.tag.split("}", 1)[1]

        proj_ver = root.findtext("version") or root.findtext("parent/version") or ""
        proj_gid = root.findtext("groupId") or root.findtext("parent/groupId") or ""
        if proj_ver:
            props["project.version"] = props["version"] = proj_ver.strip()
        if proj_gid:
            props["project.groupId"] = proj_gid.strip()

        props_el = root.find("properties")
        if props_el is not None:
            for child in props_el:
                if child.text:
                    props[child.tag] = child.text.strip()

        def resolve_vars(val: str) -> str:
            for _ in range(6):
                nv = re.sub(r"\$\{([^}]+)\}", lambda m: props.get(m.group(1), m.group(0)), val)
                if nv == val:
                    break
                val = nv
            return val.strip()

        for k in list(props):
            props[k] = resolve_vars(props[k])

        for dep in root.findall("./dependencyManagement/dependencies/dependency"):
            gid = resolve_vars(dep.findtext("groupId") or "")
            aid = resolve_vars(dep.findtext("artifactId") or "")
            ver = resolve_vars(dep.findtext("version") or "")
            if gid and aid and ver:
                managed_versions[(gid, aid)] = ver

        if pom_file == pom_chain[0]:
            for dep in root.findall("./dependencies/dependency"):
                gid = resolve_vars(dep.findtext("groupId") or "")
                aid = resolve_vars(dep.findtext("artifactId") or "")
                ver = resolve_vars(dep.findtext("version") or "")
                if not ver and (gid, aid) in managed_versions:
                    ver = managed_versions[(gid, aid)]
                if aid:
                    raw_deps.append((gid, aid, ver))

    seen = set()
    unique_deps = []
    for item in raw_deps:
        if item not in seen:
            seen.add(item)
            unique_deps.append(item)
    return unique_deps


def get_project_dependencies(
    conn: sqlite3.Connection, module_pom: str, root_pom: str
) -> tuple[list[tuple[str, str, str]], str]:
    pom_chain = collect_pom_chain(module_pom, root_pom)
    if not pom_chain:
        return [], ""

    pom_key = f"{pom_chain[0]}|{pom_chain[-1]}"
    fingerprint = compute_chain_fingerprint(pom_chain)

    row = conn.execute(
        "SELECT chain_fingerprint, source, deps_json FROM pom_snapshots WHERE pom_key = ?",
        (pom_key,),
    ).fetchone()

    if row and row[0] == fingerprint:
        return [tuple(x) for x in json.loads(row[2])], f"{row[1]} (cached)"

    print(f"Resolving dependencies via mvn for {pom_chain[0]} (root: {pom_chain[-1]})...")
    deps, source = resolve_via_mvn(pom_chain[0], pom_chain[-1])
    if not deps:
        deps = parse_pom_chain_fallback(pom_chain)
        source = "pom.xml static fallback"

    conn.execute(
        """
        INSERT INTO pom_snapshots (pom_key, chain_fingerprint, source, deps_json)
        VALUES (?, ?, ?, ?)
        ON CONFLICT(pom_key) DO UPDATE SET
            chain_fingerprint = excluded.chain_fingerprint,
            source = excluded.source,
            deps_json = excluded.deps_json
        """,
        (pom_key, fingerprint, source, json.dumps(deps)),
    )
    conn.commit()
    return deps, source


def jar_matches_pom(jar_path: str, pom_deps: list[tuple[str, str, str]]) -> bool:
    if not pom_deps:
        return False
    norm = jar_path.replace("\\", "/")
    fname = os.path.basename(norm)
    for gid, aid, ver in pom_deps:
        gid_path = gid.replace(".", "/")
        if gid_path and f"/{gid_path}/" not in norm:
            continue
        if ver and not ver.startswith("${"):
            if fname == f"{aid}-{ver}-javadoc.jar" or f"/{aid}/{ver}/" in norm:
                return True
        else:
            if fname.startswith(f"{aid}-") and fname.endswith("-javadoc.jar"):
                return True
    return False


# ---------------------------------------------------------------------------
# 3. Javadoc JAR Discovery & SQLite Indexing (Java 8/11+ & Scaladoc Support)
# ---------------------------------------------------------------------------
def discover_jars() -> dict[str, tuple[float, int]]:
    found: dict[str, tuple[float, int]] = {}
    for base in REPO_DIRS:
        if not os.path.isdir(base):
            continue
        for root, _, files in os.walk(base):
            for fn in files:
                if fn.lower().endswith("-javadoc.jar"):
                    full = os.path.join(root, fn)
                    try:
                        st = os.stat(full)
                        found[full] = (st.st_mtime, st.st_size)
                    except OSError:
                        pass
    return found


def format_anchor_label(anchor: str) -> str:
    """Normalize Java 8 ('awaitTermination-long-') and Scaladoc ('awaitTermination():Unit') anchors."""
    if "(" in anchor:
        return anchor
    if "-" in anchor:
        parts = [p for p in anchor.split("-") if p]
        if len(parts) == 1:
            return f"{parts[0]}()"
        return f"{parts[0]}({', '.join(parts[1:])})"
    return anchor


def extract_jar_metadata(jar_path: str):
    classes = []
    members = []
    # Supports Java 8 ('foo-int-'), Java 11+ ('foo(int)'), and Scaladoc ('foo(x:Int):Unit')
    anchor_re = re.compile(r'(?:id|name)=["\']([A-Za-z0-9_.$(),\[\]<>?: =+-]+)["\']')
    # Also capture inherited member links inside Java/Scaladoc class pages:
    # e.g. <a href="StreamingContext.html#awaitTermination():Unit">awaitTermination</a>
    inherited_link_re = re.compile(
        r'<a\s+[^>]*href=["\']([^"\'#]+\.html)#([^"\']+)["\'][^>]*>([A-Za-z0-9_$]+)</a>',
        re.IGNORECASE,
    )

    try:
        with zipfile.ZipFile(jar_path, "r") as zf:
            names = zf.namelist()
            name_set = set(names)

            for name in names:
                if not name.endswith(".html"):
                    continue
                base = name.rsplit("/", 1)[-1]
                if base in IGNORED_HTML or base.startswith("index-") or "/class-use/" in name:
                    continue
                fqcn = name[:-5].replace("/", ".")
                simple = base[:-5]
                classes.append((fqcn, simple, name))

            if "member-search-index.js" in name_set:
                raw = zf.read("member-search-index.js").decode("utf-8", errors="ignore")
                start, end = raw.find("["), raw.rfind("]")
                if start != -1 and end != -1:
                    for entry in json.loads(raw[start : end + 1]):
                        label = entry.get("l", "")
                        cls = entry.get("c", "")
                        pkg = entry.get("p", "")
                        url_anchor = entry.get("u", label)
                        if not label or not cls:
                            continue
                        fqcn = f"{pkg}.{cls}" if pkg else cls
                        inner = f"{pkg.replace('.', '/')}/{cls}.html" if pkg else f"{cls}.html"
                        if inner in name_set:
                            members.append((fqcn, label, f"{inner}#{urllib.parse.quote(url_anchor, safe='():,')}"))
            else:
                skip_prefixes = (
                    "navbar", "skip", "method.summary", "field.summary",
                    "constructor.summary", "method.detail", "field.detail",
                    "constructor.detail", "nested.class", "enum.constant",
                    "top", "bottom", "inh.", "search", "reset",
                )
                for fqcn, _, inner in classes:
                    content = zf.read(inner).decode("utf-8", errors="ignore")
                    seen = set()

                    # 1. Direct anchors defined on this class/object
                    for m in anchor_re.finditer(content):
                        anc = html.unescape(m.group(1)).strip()
                        if not anc or anc in seen or anc.startswith(skip_prefixes):
                            continue
                        # Skip Scaladoc structural section IDs
                        if anc in ("index", "content", "signature", "comment", "constructors", "values", "members"):
                            continue
                        seen.add(anc)
                        display_label = format_anchor_label(anc)
                        members.append((fqcn, display_label, f"{inner}#{urllib.parse.quote(anc, safe='():,')}"))

                    # 2. Inherited method links (e.g. JavaStreamingContext linking to StreamingContext#awaitTermination)
                    base_dir = posixpath.dirname(inner)
                    for lm in inherited_link_re.finditer(content):
                        rel_target, raw_frag, link_text = lm.group(1), html.unescape(lm.group(2)), lm.group(3)
                        if link_text in seen or link_text.startswith(skip_prefixes):
                            continue
                        resolved_target = posixpath.normpath(posixpath.join(base_dir, rel_target))
                        if resolved_target in name_set:
                            seen.add(link_text)
                            display_label = format_anchor_label(raw_frag)
                            members.append(
                                (fqcn, display_label, f"{resolved_target}#{urllib.parse.quote(raw_frag, safe='():,')}")
                            )
    except Exception:
        pass

    return jar_path, classes, members


def sync_cache(conn: sqlite3.Connection) -> dict[int, str]:
    disk_jars = discover_jars()
    cached = {
        row[1]: (row[0], row[2], row[3])
        for row in conn.execute("SELECT id, path, mtime, size FROM jars")
    }

    removed_ids = [cid for path, (cid, _, _) in cached.items() if path not in disk_jars]
    if removed_ids:
        conn.executemany("DELETE FROM jars WHERE id = ?", [(i,) for i in removed_ids])

    to_index = [
        path
        for path, (mtime, size) in disk_jars.items()
        if path not in cached or cached[path][1] != mtime or cached[path][2] != size
    ]

    if to_index:
        print(f"Indexing {len(to_index)} new/updated Javadoc JAR(s) into SQLite cache...")
        with concurrent.futures.ThreadPoolExecutor(max_workers=8) as pool:
            for jar_path, classes, members in pool.map(extract_jar_metadata, to_index):
                mtime, size = disk_jars[jar_path]
                if jar_path in cached:
                    jar_id = cached[jar_path][0]
                    conn.execute("DELETE FROM classes WHERE jar_id = ?", (jar_id,))
                    conn.execute("DELETE FROM members WHERE jar_id = ?", (jar_id,))
                    conn.execute(
                        "UPDATE jars SET mtime = ?, size = ?, short_path = ? WHERE id = ?",
                        (mtime, size, shorten_path(jar_path), jar_id),
                    )
                else:
                    cur = conn.execute(
                        "INSERT INTO jars (path, short_path, mtime, size) VALUES (?, ?, ?, ?)",
                        (jar_path, shorten_path(jar_path), mtime, size),
                    )
                    jar_id = cur.lastrowid

                if classes:
                    conn.executemany(
                        "INSERT INTO classes (jar_id, fqcn, simple_name, inner_path) VALUES (?, ?, ?, ?)",
                        [(jar_id, f, s, p) for f, s, p in classes],
                    )
                if members:
                    conn.executemany(
                        "INSERT INTO members (jar_id, fqcn, member_name, href) VALUES (?, ?, ?, ?)",
                        [(jar_id, f, m, h) for f, m, h in members],
                    )
        conn.commit()

    return {row[0]: row[1] for row in conn.execute("SELECT id, path FROM jars")}


# ---------------------------------------------------------------------------
# 4. Order-Independent Query Execution & HTML UI
# ---------------------------------------------------------------------------
def expand_query_tokens(q: str) -> list[str]:
    raw_parts = [t.strip() for t in q.split() if t.strip()]
    tokens: list[str] = []
    for part in raw_parts:
        if "#" in part:
            tokens.extend([s for s in part.split("#") if s])
        elif "." in part:
            tokens.extend([s for s in part.split(".") if s])
        else:
            tokens.append(part)
    return tokens


def run_queries(conn: sqlite3.Connection, q: str, mode: str, pom_jar_ids: set[int]):
    tokens = expand_query_tokens(q)
    if not tokens:
        return [], [], []

    jar_hits, class_hits, method_hits = [], [], []
    tokens_low = [t.lower() for t in tokens]

    if mode in ("auto", "jar"):
        where = " AND ".join(["path LIKE ?"] * len(tokens))
        params = [f"%{t}%" for t in tokens]
        rows = conn.execute(f"SELECT id, short_path FROM jars WHERE {where}", params).fetchall()
        rows.sort(key=lambda r: (0 if r[0] in pom_jar_ids else 1, r[1]))
        jar_hits = rows

    if mode in ("auto", "class"):
        where = " AND ".join(["(c.fqcn LIKE ? OR j.short_path LIKE ?)"] * len(tokens))
        params = []
        for t in tokens:
            params.extend([f"%{t}%", f"%{t}%"])
        rows = conn.execute(
            f"""
            SELECT c.jar_id, j.short_path, c.fqcn, c.simple_name, c.inner_path
            FROM classes c
            JOIN jars j ON c.jar_id = j.id
            WHERE {where}
            """,
            params,
        ).fetchall()
        rows.sort(
            key=lambda r: (
                0 if r[0] in pom_jar_ids else 1,
                0 if r[3].lower() in tokens_low else 1,
                len(r[2]),
            )
        )
        class_hits = rows

    if mode in ("auto", "method"):
        all_clauses = []
        params = []
        for t in tokens:
            all_clauses.append("(m.member_name LIKE ? OR m.fqcn LIKE ? OR j.short_path LIKE ?)")
            params.extend([f"%{t}%", f"%{t}%", f"%{t}%"])

        any_member_clause = "(" + " OR ".join(["m.member_name LIKE ?"] * len(tokens)) + ")"
        params.extend([f"%{t}%" for t in tokens])

        rows = conn.execute(
            f"""
            SELECT m.jar_id, j.short_path, m.fqcn, m.member_name, m.href
            FROM members m
            JOIN jars j ON m.jar_id = j.id
            WHERE {' AND '.join(all_clauses)} AND {any_member_clause}
            """,
            params,
        ).fetchall()

        def method_rank(r):
            mname_low = r[3].lower()
            base_mname = mname_low.split("(", 1)[0].split(":", 1)[0]
            exact_member = any(base_mname == tl or mname_low == tl for tl in tokens_low)
            class_simple = r[2].rsplit(".", 1)[-1].lower()
            exact_class = any(class_simple == tl for tl in tokens_low)
            return (
                0 if r[0] in pom_jar_ids else 1,
                0 if (exact_member and exact_class) else (1 if exact_member else 2),
                len(r[3]),
                r[2],
            )

        rows.sort(key=method_rank)
        method_hits = rows

    return jar_hits, class_hits, method_hits


def render_page(
    conn: sqlite3.Connection,
    q: str,
    mode: str,
    module_pom: str,
    root_pom: str,
    pom_source: str,
    pom_jar_ids: set[int],
) -> str:
    jar_hits, class_hits, method_hits = run_queries(conn, q, mode, pom_jar_ids)

    def badge(jid: int) -> str:
        return '<span class="pom-badge">project dep</span> ' if jid in pom_jar_ids else ""

    sections = []
    if method_hits:
        items = [
            f'<li>{badge(jid)}<a href="/jar/{jid}/{href}" target="_blank"><strong>{html.escape(mname)}</strong></a> '
            f'in <code>{html.escape(fqcn)}</code> <small>({html.escape(short)})</small></li>'
            for jid, short, fqcn, mname, href in method_hits[:250]
        ]
        sections.append(f"<h3>Method / Member Matches ({len(method_hits)})</h3><ol>{''.join(items)}</ol>")

    if class_hits:
        items = [
            f'<li>{badge(jid)}<a href="/jar/{jid}/{inner}" target="_blank"><strong>{html.escape(fqcn)}</strong></a> '
            f'<small>({html.escape(short)})</small></li>'
            for jid, short, fqcn, _, inner in class_hits[:250]
        ]
        sections.append(f"<h3>Class Matches ({len(class_hits)})</h3><ol>{''.join(items)}</ol>")

    if jar_hits:
        items = [
            f'<li>{badge(jid)}<a href="/jar/{jid}/index.html" target="_blank">{html.escape(short)}</a></li>'
            for jid, short in jar_hits
        ]
        sections.append(f"<h3>Javadoc JAR Matches ({len(jar_hits)})</h3><ol>{''.join(items)}</ol>")

    if not sections:
        all_jars = conn.execute("SELECT id, short_path FROM jars ORDER BY short_path").fetchall()
        all_jars.sort(key=lambda r: (0 if r[0] in pom_jar_ids else 1, r[1]))
        items = [
            f'<li>{badge(jid)}<a href="/jar/{jid}/index.html" target="_blank">{html.escape(short)}</a></li>'
            for jid, short in all_jars
        ]
        sections.append(
            f'<p style="color:#c0392b;">No matches for <code>{html.escape(q)}</code>. '
            f'Showing all {len(all_jars)} cached Javadoc JARs:</p><ol>{"".join(items)}</ol>'
        )

    if module_pom:
        root_note = (
            f" (reactor root: <code>{html.escape(root_pom)}</code>)"
            if root_pom and os.path.abspath(root_pom) != os.path.abspath(module_pom)
            else ""
        )
        pom_note = (
            f'<p class="pom-info">Module POM: <code>{html.escape(module_pom)}</code>{root_note} '
            f'via <strong>{html.escape(pom_source)}</strong> '
            f'({len(pom_jar_ids)} matching Javadoc JAR(s) prioritized)</p>'
        )
    else:
        pom_note = ""

    return f"""<!doctype html>
<html>
<head>
  <meta charset="utf-8">
  <title>Javadoc Search - {html.escape(q)}</title>
  <style>
    body {{ font-family: -apple-system, BlinkMacSystemFont, "Segoe UI", Roboto, sans-serif; margin: 2rem; line-height: 1.55; max-width: 1150px; }}
    form {{ display: flex; gap: 8px; margin-bottom: 1rem; }}
    input[type=text] {{ flex: 1; padding: 8px 12px; font-size: 15px; border: 1px solid #ccc; border-radius: 6px; }}
    select, button {{ padding: 8px 14px; font-size: 14px; border-radius: 6px; border: 1px solid #ccc; cursor: pointer; }}
    button {{ background: #0366d6; color: #fff; border-color: #0366d6; }}
    code {{ background: #f4f4f4; padding: 2px 5px; border-radius: 4px; }}
    small {{ color: #666; }}
    li {{ margin: 5px 0; }}
    a {{ text-decoration: none; color: #0366d6; }}
    a:hover {{ text-decoration: underline; }}
    .pom-badge {{ background: #2ea44f; color: #fff; font-size: 11px; font-weight: 600; padding: 2px 6px; border-radius: 4px; vertical-align: middle; }}
    .pom-info {{ font-size: 13px; color: #444; margin-top: -6px; margin-bottom: 16px; }}
  </style>
</head>
<body>
  <h2>Local Javadoc Search</h2>
  <form method="GET" action="/">
    <input type="text" name="q" value="{html.escape(q)}" placeholder="Class, method (e.g. awaitTermination or JavaStreamingContext awaitTermination), or JAR...">
    <select name="mode">
      <option value="auto" {"selected" if mode == "auto" else ""}>Auto (Class + Method + JAR)</option>
      <option value="class" {"selected" if mode == "class" else ""}>Class Only</option>
      <option value="method" {"selected" if mode == "method" else ""}>Method / Member Only</option>
      <option value="jar" {"selected" if mode == "jar" else ""}>JAR Only</option>
    </select>
    <button type="submit">Search</button>
  </form>
  {pom_note}
  {''.join(sections)}
</body>
</html>"""


class ThreadedHTTPServer(socketserver.ThreadingMixIn, http.server.HTTPServer):
    daemon_threads = True
    allow_reuse_address = True


def pick_direct_url(
    base_url: str,
    q: str,
    mode: str,
    jar_hits: list,
    class_hits: list,
    method_hits: list,
    pom_jar_ids: set[int],
) -> str | None:
    tokens = expand_query_tokens(q)
    if not tokens:
        return None
    tokens_low = [t.lower() for t in tokens]

    def resolve_class_target() -> str | None:
        if not class_hits:
            return None
        exact = [h for h in class_hits if len(tokens) == 1 and h[3].lower() == tokens_low[0]]
        pom_exact = [h for h in exact if h[0] in pom_jar_ids]
        pom_all = [h for h in class_hits if h[0] in pom_jar_ids]

        chosen = None
        if len(pom_exact) == 1:
            chosen = pom_exact[0]
        elif len(exact) == 1:
            chosen = exact[0]
        elif len(pom_all) == 1:
            chosen = pom_all[0]
        elif len(class_hits) == 1:
            chosen = class_hits[0]
        return f"{base_url}/jar/{chosen[0]}/{chosen[4]}" if chosen else None

    def resolve_method_target() -> str | None:
        if not method_hits:
            return None
        exact_m = [
            h for h in method_hits
            if h[3].lower().split("(", 1)[0].split(":", 1)[0] in tokens_low or h[3].lower() in tokens_low
        ]
        pom_exact_m = [h for h in exact_m if h[0] in pom_jar_ids]
        pom_all_m = [h for h in method_hits if h[0] in pom_jar_ids]

        chosen = None
        if len(pom_exact_m) == 1:
            chosen = pom_exact_m[0]
        elif len(exact_m) == 1:
            chosen = exact_m[0]
        elif len(pom_all_m) == 1:
            chosen = pom_all_m[0]
        elif len(method_hits) == 1:
            chosen = method_hits[0]
        return f"{base_url}/jar/{chosen[0]}/{chosen[4]}" if chosen else None

    if mode == "class":
        return resolve_class_target()
    if mode == "method":
        return resolve_method_target()
    if mode == "jar":
        if jar_hits:
            pom_j = [h for h in jar_hits if h[0] in pom_jar_ids]
            chosen = pom_j[0] if len(pom_j) == 1 else (jar_hits[0] if len(jar_hits) == 1 else None)
            return f"{base_url}/jar/{chosen[0]}/index.html" if chosen else None
        return None

    if method_hits and (not class_hits or len(tokens) >= 2):
        direct_m = resolve_method_target()
        if direct_m:
            return direct_m

    if class_hits:
        return resolve_class_target()
    return resolve_method_target()


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("--mode", default="auto")
    parser.add_argument("--port", type=int, default=0)
    parser.add_argument("--cache", required=True)
    parser.add_argument("--pom", default="")
    parser.add_argument("--root-pom", default="")
    parser.add_argument("--rebuild", type=int, default=0)
    parser.add_argument("--fetch", type=int, default=0)
    parser.add_argument("terms", nargs="*")
    args = parser.parse_args()

    if args.fetch:
        fetch_javadocs_via_mvn(args.pom, args.root_pom)

    conn = init_db(args.cache, rebuild=bool(args.rebuild))
    jar_map = sync_cache(conn)

    if not jar_map:
        print("No *-javadoc.jar files found in ~/.ivy2 or ~/.m2.", file=sys.stderr)
        sys.exit(1)

    if not args.terms:
        print(f"SQLite index synced ({len(jar_map)} JARs cached at {args.cache}).")
        return

    pom_deps, pom_source = get_project_dependencies(conn, args.pom, args.root_pom)
    pom_jar_ids = {jid for jid, path in jar_map.items() if jar_matches_pom(path, pom_deps)}

    raw_query = " ".join(args.terms).strip()
    db_lock = threading.Lock()

    class Handler(http.server.BaseHTTPRequestHandler):
        last_activity = time.time()

        def log_message(self, format, *a):
            pass

        def do_GET(self):
            Handler.last_activity = time.time()
            parsed = urllib.parse.urlparse(self.path)
            path = urllib.parse.unquote(parsed.path)
            params = urllib.parse.parse_qs(parsed.query)

            if path in ("", "/"):
                q = params.get("q", [raw_query])[0].strip()
                m = params.get("mode", [args.mode])[0].strip()
                with db_lock:
                    body = render_page(
                        conn, q, m, args.pom, args.root_pom, pom_source, pom_jar_ids
                    ).encode("utf-8")
                self.send_response(200)
                self.send_header("Content-Type", "text/html; charset=utf-8")
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                self.wfile.write(body)
                return

            if path.startswith("/jar/"):
                parts = path.split("/", 3)
                if len(parts) < 3 or not parts[2].isdigit() or int(parts[2]) not in jar_map:
                    self.send_error(404, "JAR not found")
                    return
                jar_file = jar_map[int(parts[2])]
                inner = parts[3] if len(parts) == 4 and parts[3] else "index.html"
                if inner.endswith("/"):
                    inner += "index.html"
                try:
                    with zipfile.ZipFile(jar_file, "r") as zf:
                        data = zf.read(inner)
                except KeyError:
                    self.send_error(404, f"File not found in JAR: {inner}")
                    return
                except Exception as exc:
                    self.send_error(500, str(exc))
                    return

                ctype, _ = mimetypes.guess_type(inner)
                self.send_response(200)
                self.send_header("Content-Type", ctype or "application/octet-stream")
                self.send_header("Content-Length", str(len(data)))
                self.end_headers()
                self.wfile.write(data)
                return

            self.send_error(404, "Not Found")

    server = ThreadedHTTPServer(("127.0.0.1", args.port), Handler)
    actual_port = server.server_address[1]
    base_url = f"http://127.0.0.1:{actual_port}"

    with db_lock:
        jar_hits, class_hits, method_hits = run_queries(conn, raw_query, args.mode, pom_jar_ids)

    direct_url = pick_direct_url(
        base_url, raw_query, args.mode, jar_hits, class_hits, method_hits, pom_jar_ids
    )
    target_url = direct_url or f"{base_url}/?q={urllib.parse.quote(raw_query)}&mode={urllib.parse.quote(args.mode)}"

    print(f"Serving {len(jar_map)} cached JAR(s) -> {target_url}")

    browser = os.environ.get("JDFF_BROWSER", "").strip()
    if sys.platform == "darwin":
        if browser:
            subprocess.Popen(["open", "-a", browser, target_url])
        else:
            for app in ("Google Chrome", "Firefox"):
                if os.path.exists(f"/Applications/{app}.app"):
                    subprocess.Popen(["open", "-a", app, target_url])
                    break
            else:
                subprocess.Popen(["open", target_url])
    else:
        if browser:
            subprocess.Popen([browser, target_url])
        else:
            subprocess.Popen(["xdg-open", target_url])

    def idle_watchdog():
        while True:
            time.sleep(60)
            if time.time() - Handler.last_activity > 1800:
                server.shutdown()
                break

    threading.Thread(target=idle_watchdog, daemon=True).start()
    server.serve_forever()


if __name__ == "__main__":
    main()