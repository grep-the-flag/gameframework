// Package traefikplugin is the owned Traefik middleware of ADR-0008: the three jobs on the proxy's
// trust boundary that no stock middleware can do, in one reviewed component.
//
//   - Rule 6: every path under /internal/ is answered 404 before anything is forwarded — the
//     minigames' lifecycle endpoints (SDK contract §4.1) share the player-facing port, so no
//     network boundary can keep them off the player route.
//   - Rule 2: the framework's cookies are removed from the request the game receives; the
//     session cookie is domain-wide, so the browser sends it to every game's host.
//   - Rule 5: a Set-Cookie the game answers with is dropped when it carries a Domain attribute or
//     a framework cookie's name; a game may set host-only cookies of its own and nothing else.
//
// Standard library only: Traefik interprets the plugin with Yaegi.
package traefikplugin

import (
	"context"
	"net/http"
	"net/url"
	"path"
	"strings"
)

// The framework's cookies, by the names api-surface.md §2.2 makes contract (ADR-0007's session
// cookie and its pre-session cookie).
const (
	sessionCookieName    = "__Secure-gf_session"
	presessionCookieName = "__Host-gf_presession"
)

// Config is the plugin's configuration. It has nothing to configure: the three rules are the
// contract, not a deployment choice.
type Config struct{}

// CreateConfig returns the plugin's configuration.
func CreateConfig() *Config {
	return &Config{}
}

type hygiene struct {
	next http.Handler
}

// New builds the middleware in front of next.
func New(_ context.Context, next http.Handler, _ *Config, _ string) (http.Handler, error) {
	return &hygiene{next: next}, nil
}

func (h *hygiene) ServeHTTP(rw http.ResponseWriter, req *http.Request) {
	if refusesPath(req) {
		rw.WriteHeader(http.StatusNotFound)
		return
	}
	stripFrameworkCookies(req.Header)
	h.next.ServeHTTP(&setCookieFilter{ResponseWriter: rw}, req)
}

// --- Rule 6 ---

// refusesPath checks the path the proxy will forward. Traefik's proxies build the upstream path
// from RequestURI whenever it is set and parses, and from req.URL otherwise, so both are checked.
func refusesPath(req *http.Request) bool {
	if underInternal(req.URL.EscapedPath()) {
		return true
	}
	if req.RequestURI != "" {
		if u, err := url.ParseRequestURI(req.RequestURI); err == nil {
			return underInternal(u.EscapedPath())
		}
	}
	return false
}

// underInternal reports whether p lies under /internal/ at any stage of its normalization: as
// sent, and after each round of percent-decoding until decoding changes nothing, each stage both
// as it stands and after path.Clean, compared case-insensitively. Refusing when any stage
// matches means no server behind the proxy — decoding once, twice or not at all, cleaning dot
// segments or not, matching case or not — can read the path as a lifecycle path the proxy let
// through.
func underInternal(p string) bool {
	for {
		if internalForm(p) || internalForm(path.Clean("/"+p)) {
			return true
		}
		decoded := percentDecode(p)
		if decoded == p {
			return false
		}
		p = decoded
	}
}

func internalForm(p string) bool {
	p = strings.ToLower(p)
	return p == "/internal" || strings.HasPrefix(p, "/internal/")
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
	return name == sessionCookieName || name == presessionCookieName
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

// filterSetCookies drops every Set-Cookie value allowedSetCookie refuses, under any spelling of
// the key: net/http writes a header map's keys as they are stored.
func filterSetCookies(header http.Header) {
	for key, values := range header {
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

// setCookieFilter filters the response header at the moment it is committed — by WriteHeader, by
// the first Write or by a Flush, whichever comes first — and leaves it alone afterwards.
type setCookieFilter struct {
	http.ResponseWriter
	committed bool
}

func (f *setCookieFilter) WriteHeader(code int) {
	if !f.committed {
		filterSetCookies(f.ResponseWriter.Header())
	}
	// A 1xx is informational and leaves the final header still to come.
	if code >= http.StatusOK {
		f.committed = true
	}
	f.ResponseWriter.WriteHeader(code)
}

func (f *setCookieFilter) Write(b []byte) (int, error) {
	if !f.committed {
		filterSetCookies(f.ResponseWriter.Header())
		f.committed = true
	}
	return f.ResponseWriter.Write(b)
}

func (f *setCookieFilter) Flush() {
	if !f.committed {
		filterSetCookies(f.ResponseWriter.Header())
		f.committed = true
	}
	if flusher, ok := f.ResponseWriter.(http.Flusher); ok {
		flusher.Flush()
	}
}
