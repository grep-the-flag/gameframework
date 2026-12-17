// Package traefikplugin is the owned Traefik middleware of ADR-0008: the three jobs on the proxy's
// trust boundary that no stock middleware can do, in one reviewed component.
//
//   - Rule 6: every path under /internal/ is answered 404 before anything is forwarded — the
//     minigames' lifecycle endpoints (SDK contract §4.1) share the player-facing port, so no
//     network boundary can keep them off the player route. The framework's routers answer the
//     solved callback the same way: a game reaches it through the callback ingress, never here.
//   - Rule 2: the framework's cookies are removed from the request the game receives; the
//     session cookie is domain-wide, so the browser sends it to every game's host.
//   - Rule 5: a Set-Cookie the game answers with is dropped when it carries a Domain attribute or
//     a framework cookie's name; a game may set host-only cookies of its own and nothing else.
//     Its Clear-Site-Data is dropped whole: the header's "cookies" directive clears the cookies of
//     the whole site, the framework's session among them.
//
// Every route the proxy publishes carries it, in one of two modes: a game's router and the
// catch-all in "game" mode, all three rules; the framework's own routers in "framework" mode, rule
// 6 alone, with the callback path — the API's login sets the session cookie, with its Domain,
// through them.
//
// Standard library only: Traefik interprets the plugin with Yaegi (its v2 runtime, .traefik.yml).
package traefikplugin

import (
	"bufio"
	"bytes"
	"context"
	"errors"
	"fmt"
	"net"
	"net/http"
	"net/url"
	"path"
	"strings"
)

// The framework's cookies, by the names api-surface.md §2.2 makes contract (ADR-0007's session
// cookie, the binding beside it and its pre-session cookie).
const (
	sessionCookieName    = "__Secure-gf_session"
	bindingCookieName    = "__Host-gf_binding"
	presessionCookieName = "__Host-gf_presession"
)

// The modes, as the proxy configuration the backend renders names them.
const (
	gameMode      = "game"
	frameworkMode = "framework"
)

// The paths refused at the edge, each with whatever lies under it: the lifecycle prefix in both
// modes, the API's solved callback (api-surface.md §2.9) in the framework's alone.
const (
	internalPath = "/internal"
	callbackPath = "/api/v1/callback/solved"
)

// Config is the plugin's configuration: the mode alone, which every instance must name. The rules
// themselves are the contract, not a deployment choice.
type Config struct {
	Mode string `json:"mode,omitempty"`
}

// CreateConfig returns the plugin's configuration with no mode: there is no default.
func CreateConfig() *Config {
	return &Config{}
}

type hygiene struct {
	next http.Handler
	game bool
}

// New builds the middleware in front of next, refusing a configuration that names no known mode:
// Traefik then serves nothing through the router that carries it.
func New(_ context.Context, next http.Handler, config *Config, name string) (http.Handler, error) {
	switch config.Mode {
	case gameMode:
		return &hygiene{next: next, game: true}, nil
	case frameworkMode:
		return &hygiene{next: next}, nil
	}
	return nil, fmt.Errorf("%s: mode must be %q or %q, not %q", name, gameMode, frameworkMode, config.Mode)
}

func (h *hygiene) ServeHTTP(rw http.ResponseWriter, req *http.Request) {
	if refusesPath(req, internalPath) || (!h.game && refusesPath(req, callbackPath)) {
		rw.WriteHeader(http.StatusNotFound)
		return
	}
	if !h.game {
		h.next.ServeHTTP(rw, req)
		return
	}
	stripFrameworkCookies(req.Header)
	h.next.ServeHTTP(&responseFilter{ResponseWriter: rw}, req)
}

// --- Rule 6 ---

// refusesPath checks the path the proxy will forward against one refused path. Traefik's proxies
// build the upstream path from RequestURI whenever it is set and parses, and from req.URL
// otherwise, so both are checked.
func refusesPath(req *http.Request, refused string) bool {
	if reaches(req.URL.EscapedPath(), refused) {
		return true
	}
	if req.RequestURI != "" {
		if u, err := url.ParseRequestURI(req.RequestURI); err == nil {
			return reaches(u.EscapedPath(), refused)
		}
	}
	return false
}

// reaches reports whether p is the refused path or lies under it at any stage of its
// normalization: as sent, and after each round of percent-decoding until decoding changes
// nothing. A stage containing NUL is refused outright; otherwise its backslashes are read as
// slashes and it is judged as it stands and after path.Clean, compared case-insensitively.
// Refusing when any stage matches means no server behind the proxy — decoding once, twice or not
// at all, cleaning dot segments or not, taking a backslash for a separator or not, matching case
// or not — can read the path as one the proxy let through.
func reaches(p, refused string) bool {
	for {
		if strings.IndexByte(p, 0) >= 0 {
			return true
		}
		p = strings.ReplaceAll(p, `\`, "/")
		if atOrUnder(p, refused) || atOrUnder(path.Clean("/"+p), refused) {
			return true
		}
		decoded := percentDecode(p)
		if decoded == p {
			return false
		}
		p = decoded
	}
}

func atOrUnder(p, refused string) bool {
	p = strings.ToLower(p)
	return p == refused || strings.HasPrefix(p, refused+"/")
}

// percentDecode decodes every well-formed %XX escape and leaves a malformed one as it stands,
// where url.PathUnescape would give up on the whole string. Each pass that changes anything
// shortens the string, so repeating it until nothing changes terminates.
func percentDecode(s string) string {
	var b strings.Builder
	for i := 0; i < len(s); i++ {
		if s[i] == '%' && i+2 < len(s) && isHex(s[i+1]) && isHex(s[i+2]) {
			b.WriteByte(unhex(s[i+1])<<4 | unhex(s[i+2]))
			i += 2
			continue
		}
		b.WriteByte(s[i])
	}
	return b.String()
}

func isHex(c byte) bool {
	return ('0' <= c && c <= '9') || ('a' <= c && c <= 'f') || ('A' <= c && c <= 'F')
}

func unhex(c byte) byte {
	switch {
	case '0' <= c && c <= '9':
		return c - '0'
	case 'a' <= c && c <= 'f':
		return c - 'a' + 10
	default:
		return c - 'A' + 10
	}
}

// --- Rule 2 ---

func isFrameworkCookie(name string) bool {
	return name == sessionCookieName || name == bindingCookieName || name == presessionCookieName
}

// cookieName is the name of one name=value pair, trimmed; a pair without "=" has the empty name,
// which is how browsers store it and how the backend's cookie parser reads it.
func cookieName(pair string) string {
	i := strings.Index(pair, "=")
	if i < 0 {
		return ""
	}
	return strings.TrimSpace(pair[:i])
}

// stripFrameworkCookies removes every framework cookie from every Cookie field. The fields are
// rewritten — into one, as an HTTP/1.1 hop carries them — only when something was removed, so a
// request carrying only the game's own cookies reaches it exactly as the browser sent it.
func stripFrameworkCookies(header http.Header) {
	var kept []string
	removed := false
	for key, values := range header {
		if !strings.EqualFold(key, "Cookie") {
			continue
		}
		for _, value := range values {
			for _, pair := range strings.Split(value, ";") {
				pair = strings.TrimSpace(pair)
				if pair == "" {
					continue
				}
				if isFrameworkCookie(cookieName(pair)) {
					removed = true
					continue
				}
				kept = append(kept, pair)
			}
		}
	}
	if !removed {
		return
	}
	for key := range header {
		if strings.EqualFold(key, "Cookie") {
			delete(header, key)
		}
	}
	if len(kept) > 0 {
		header.Set("Cookie", strings.Join(kept, "; "))
	}
}

// --- Rule 5 ---

// allowedSetCookie reports whether one Set-Cookie value is a host-only cookie of the game's own:
// no Domain attribute, whatever its case, spacing or value (an empty one included), and not a
// framework cookie's name.
func allowedSetCookie(value string) bool {
	parts := strings.Split(value, ";")
	if isFrameworkCookie(cookieName(parts[0])) {
		return false
	}
	for _, attribute := range parts[1:] {
		name := attribute
		if i := strings.Index(attribute, "="); i >= 0 {
			name = attribute[:i]
		}
		if strings.EqualFold(strings.TrimSpace(name), "Domain") {
			return false
		}
	}
	return true
}

const clearSiteDataHeader = "Clear-Site-Data"

// filterResponse drops every Set-Cookie value allowedSetCookie refuses and every
// Clear-Site-Data, under any spelling of the key: net/http writes a header map's keys as they are
// stored.
func filterResponse(header http.Header) {
	for key, values := range header {
		if strings.EqualFold(key, clearSiteDataHeader) {
			delete(header, key)
			continue
		}
		if !strings.EqualFold(key, "Set-Cookie") {
			continue
		}
		var kept []string
		for _, value := range values {
			if allowedSetCookie(value) {
				kept = append(kept, value)
			}
		}
		if len(kept) == 0 {
			delete(header, key)
		} else {
			header[key] = kept
		}
	}
}

// responseFilter filters the response header at the moment it is committed — by WriteHeader, by
// the first Write or by a Flush, whichever comes first — and leaves it alone afterwards. A
// connection taken over with Hijack gets the same filter on the response head written onto it,
// which is where both of Traefik's proxies write an upgrade's 101.
type responseFilter struct {
	http.ResponseWriter
	committed bool
}

func (f *responseFilter) WriteHeader(code int) {
	if !f.committed {
		filterResponse(f.ResponseWriter.Header())
	}
	// A 1xx is informational and leaves the final header still to come.
	if code >= http.StatusOK {
		f.committed = true
	}
	f.ResponseWriter.WriteHeader(code)
}

func (f *responseFilter) Write(b []byte) (int, error) {
	if !f.committed {
		filterResponse(f.ResponseWriter.Header())
		f.committed = true
	}
	return f.ResponseWriter.Write(b)
}

func (f *responseFilter) Flush() {
	if !f.committed {
		filterResponse(f.ResponseWriter.Header())
		f.committed = true
	}
	_ = http.NewResponseController(f.ResponseWriter).Flush()
}

// Hijack hands over the connection with the response head written onto it filtered.
func (f *responseFilter) Hijack() (net.Conn, *bufio.ReadWriter, error) {
	conn, brw, err := http.NewResponseController(f.ResponseWriter).Hijack()
	if err != nil {
		return nil, nil, err
	}
	filtered := &headFilter{Conn: conn}
	return filtered, bufio.NewReadWriter(brw.Reader, bufio.NewWriter(filtered)), nil
}

// Unwrap lets net/http's ResponseController reach the writer below for what the filter does not
// answer itself (deadlines, full duplex); Flush and Hijack it answers, so they never bypass it.
func (f *responseFilter) Unwrap() http.ResponseWriter {
	return f.ResponseWriter
}

// --- Rule 5 on a hijacked connection ---

var headEnd = []byte("\r\n\r\n")

// errHeadTooLarge closes a connection whose response head outgrows net/http's own bound on one:
// a head that cannot be filtered is never passed on.
var errHeadTooLarge = errors.New("traefikplugin: response head on a hijacked connection too large")

// headFilter holds back what is written onto a hijacked connection until the response head is
// complete, writes the head with the Set-Cookie fields allowedSetCookie refuses and every
// Clear-Site-Data field taken out, and passes everything after it through untouched.
type headFilter struct {
	net.Conn
	head   []byte
	passed bool
}

func (c *headFilter) Write(b []byte) (int, error) {
	if c.passed {
		return c.Conn.Write(b)
	}
	c.head = append(c.head, b...)
	end := bytes.Index(c.head, headEnd)
	if end < 0 {
		if len(c.head) > http.DefaultMaxHeaderBytes {
			c.head = nil
			_ = c.Conn.Close()
			return 0, errHeadTooLarge
		}
		return len(b), nil
	}
	out := append(filterHead(c.head[:end]), headEnd...)
	out = append(out, c.head[end+len(headEnd):]...)
	c.head = nil
	c.passed = true
	if _, err := c.Conn.Write(out); err != nil {
		return 0, err
	}
	return len(b), nil
}

// filterHead takes a response head — its status line and header fields, CRLF-separated, without
// the blank line that ends it — and drops each Set-Cookie field allowedSetCookie refuses and each
// Clear-Site-Data field. A field folded onto continuation lines (obs-fold, a line starting with a
// space or a tab) is judged and kept or dropped whole.
func filterHead(head []byte) []byte {
	lines := strings.Split(string(head), "\r\n")
	kept := []string{lines[0]}
	for i := 1; i < len(lines); {
		field := []string{lines[i]}
		for i++; i < len(lines) && (strings.HasPrefix(lines[i], " ") || strings.HasPrefix(lines[i], "\t")); i++ {
			field = append(field, lines[i])
		}
		name, value, ok := strings.Cut(field[0], ":")
		name = strings.TrimSpace(name)
		if ok && strings.EqualFold(name, clearSiteDataHeader) {
			continue
		}
		if ok && strings.EqualFold(name, "Set-Cookie") {
			for _, continuation := range field[1:] {
				value += " " + strings.TrimSpace(continuation)
			}
			if !allowedSetCookie(strings.TrimSpace(value)) {
				continue
			}
		}
		kept = append(kept, field...)
	}
	return []byte(strings.Join(kept, "\r\n"))
}
