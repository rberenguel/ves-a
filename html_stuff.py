# By having it as strings in Python I make it more obvious it is loaded
# only once. Also, less of a hassle.

search_xml_template = """<?xml version="1.0" encoding="UTF-8"?>
<OpenSearchDescription xmlns="http://a9.com/-/spec/opensearch/1.1/">
    <ShortName>go</ShortName>
    <Description>ves-a Shortlink Redirector</Description>
    <Url type="text/html" method="get" template="http://{host}/q?to={{searchTerms}}"/>
</OpenSearchDescription>
"""

search_xml = search_xml_template.format(host="go")


def generate_search_xml(host="go"):
    clean = "".join(
        c for c in host
        if ("a" <= c <= "z") or ("A" <= c <= "Z") or ("0" <= c <= "9") or c in ".-:"
    )
    return search_xml_template.format(host=clean or "go")

css = """
:root {
  color-scheme: dark;
}

* {
  box-sizing: border-box;
}

body {
  font-family: ui-monospace, SFMono-Regular, Menlo, Monaco, Consolas, monospace;
  background: #0d1117;
  color: #e6edf3;
  max-width: 720px;
  margin: 0 auto;
  padding: 2rem 1rem;
}

h2 {
  font-size: 1.8rem;
  font-weight: 600;
  margin: 0 0 1.75rem;
  text-align: center;
  letter-spacing: 2px;
  color: #f0f6fc;
}

h3 {
  font-size: 0.9rem;
  font-weight: 600;
  text-transform: uppercase;
  letter-spacing: 1px;
  color: #8b949e;
  margin: 0 0 0.75rem;
}

form {
  background: #161b22;
  border: 1px solid #30363d;
  border-radius: 10px;
  padding: 1.25rem;
  display: flex;
  flex-direction: column;
  gap: 0.75rem;
  margin-bottom: 1.5rem;
}

.form-container {
  display: flex;
  flex-direction: column;
  gap: 0.6rem;
}

.row {
  display: flex;
  align-items: center;
  gap: 0.6rem;
}

.col-1 {
  flex: 0 0 140px;
}

.col-2 {
  flex: 1 1 auto;
}

.col-3 {
  flex: 0 0 2.4rem;
  display: flex;
  justify-content: center;
}

input[type="text"],
input[type="search"] {
  width: 100%;
  padding: 0.65rem 0.75rem;
  font-family: inherit;
  font-size: 0.92rem;
  background: #0d1117;
  color: #e6edf3;
  border: 1px solid #30363d;
  border-radius: 6px;
  transition: border-color 0.15s ease, box-shadow 0.15s ease;
}

input[type="text"]::placeholder,
input[type="search"]::placeholder {
  color: #484f58;
}

input[type="text"]:focus,
input[type="search"]:focus {
  outline: none;
  border-color: #58a6ff;
  box-shadow: 0 0 0 3px rgba(88, 166, 255, 0.15);
}

.quick-search {
  padding: 0.85rem 1.25rem;
}

.quick-search button[type="submit"] {
  align-self: auto;
  flex: 0 0 auto;
}

input[type="text"]:read-only {
  background: #12161d;
  border-color: #21262d;
  color: #8b949e;
  cursor: default;
}

input[type="checkbox"] {
  width: 2rem;
  height: 2rem;
  margin: 0;
  appearance: none;
  background: #0d1117;
  border: 1px solid #30363d;
  border-radius: 6px;
  cursor: pointer;
  display: grid;
  place-items: center;
  transition: background-color 0.15s ease, border-color 0.15s ease;
}

input[type="checkbox"]:hover {
  border-color: #f85149;
}

input[type="checkbox"]:checked {
  background: #da3633;
  border-color: #f85149;
}

input[type="checkbox"]:checked::before {
  content: "\\2713";
  color: #ffffff;
  font-size: 1rem;
  font-weight: 700;
  line-height: 1;
}

button[type="submit"] {
  align-self: flex-end;
  font-family: inherit;
  font-size: 0.9rem;
  font-weight: 600;
  background: #238636;
  color: #ffffff;
  padding: 0.65rem 1.25rem;
  border: 1px solid rgba(240, 246, 252, 0.1);
  border-radius: 6px;
  cursor: pointer;
  transition: background-color 0.15s ease;
}

button[type="submit"]:hover {
  background: #2ea043;
}

button.danger {
  background: #21262d;
  color: #f85149;
  border-color: #30363d;
}

button.danger:hover {
  background: #da3633;
  color: #ffffff;
  border-color: #f85149;
}

.status {
  font-size: 0.8rem;
  color: #8b949e;
  text-align: center;
  padding-top: 0.5rem;
}
"""

settings_page_outer = """<!DOCTYPE html>
<html>
<head>
<meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<title>ves-a Admin</title>
<link rel="search" type="application/opensearchdescription+xml" title="go" href="/redirect_search.xml">
<style>
{css}
</style>
</head>
<body>
    <h2>go/admin</h2>
    <form method="get" action="/q" class="quick-search">
        <div class="row">
            <div class="col-2"><input type="search" name="to" placeholder="Jump to shortlink (submit once to teach Safari Quick Website Search)" required></div>
            <button type="submit">Go</button>
        </div>
    </form>
    <form method="post" action="/admin">
        <h3>Add / Edit Redirects</h3>
        <input type="hidden" name="action" value="save">
        <div id="saving" class="form-container">
            {saving_rows}
        </div>
        <button type="submit">Save Changes</button>
    </form>

    <form method="post" action="/admin">
        <h3>Delete Redirects</h3>
        <input type="hidden" name="action" value="delete">
        <div id="deleting" class="form-container">
            {deleting_rows}
        </div>
        <button type="submit" class="danger">Delete Selected</button>
    </form>
    {status_html}
</body>
</html>
"""


def _esc(val):
    return (
        val.replace("&", "&amp;")
        .replace('"', "&quot;")
        .replace("<", "&lt;")
        .replace(">", "&gt;")
    )


def get_rows(redirects, kind="saving"):
    table_rows = []
    for i, (path, url) in enumerate(redirects.items()):
        short = path.lstrip("/")
        esc_short = _esc(short)
        esc_url = _esc(url)
        if kind == "saving":
            extra_row = ""
            readonly = ""
            p_name = "path_%d" % i
            u_name = "url_%d" % i
        else:
            extra_row = '<div class="col-3"><input type="checkbox" name="delete" value="%s"></div>' % esc_short
            readonly = "readonly"
            p_name = "ro_path_%d" % i
            u_name = "ro_url_%d" % i
        table_rows.append(
            '<div class="row">'
            '<div class="col-1"><input type="text" name="%s" value="%s" %s></div>'
            '<div class="col-2"><input type="text" name="%s" value="%s" %s></div>'
            "%s"
            "</div>" % (p_name, esc_short, readonly, u_name, esc_url, readonly, extra_row)
        )

    if kind == "saving":
        i = len(redirects)
        table_rows.append(
            '<div class="row">'
            '<div class="col-1"><input type="text" name="path_%d" value="" placeholder="short"></div>'
            '<div class="col-2"><input type="text" name="url_%d" value="" placeholder="https://..."></div>'
            "</div>" % (i, i)
        )

    return "\n".join(table_rows)


def generate_settings_page(redirects, status_info=None):
    saving_rows = get_rows(redirects, kind="saving")
    deleting_rows = get_rows(redirects, kind="deleting")
    status_html = ""
    if status_info:
        status_html = '<div class="status">%s</div>' % _esc(status_info)

    return settings_page_outer.format(
        saving_rows=saving_rows,
        deleting_rows=deleting_rows,
        css=css,
        status_html=status_html,
    )
