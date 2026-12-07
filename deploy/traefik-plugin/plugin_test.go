package traefikplugin

import (
	"context"
	"net/http"
	"net/http/httptest"
	"strings"
	"testing"
)

// The framework's cookies, spelled here independently of the implementation: api-surface.md §2.2
// makes these names contract, and backend/src/gameframework/services/sessions.py sets them.
const (
	testSessionCookie    = "__Secure-gf_session"
	testPresessionCookie = "__Host-gf_presession"
)

// recordingNext is the handler behind the plugin: it records whether it was reached, the request
// header it received and the Cookie fields in it, and answers with whatever respond does.
type recordingNext struct {
	called  bool
	header  http.Header
	cookies []string
	respond func(rw http.ResponseWriter)
}

func (n *recordingNext) ServeHTTP(rw http.ResponseWriter, req *http.Request) {
	n.called = true
	n.header = req.Header.Clone()
	for key, values := range req.Header {
		if strings.EqualFold(key, "Cookie") {
			n.cookies = append(n.cookies, values...)
		}
	}
	if n.respond != nil {
		n.respond(rw)
		return
	}
	rw.WriteHeader(http.StatusOK)
}

func serve(t *testing.T, next *recordingNext, req *http.Request) *http.Response {
	t.Helper()
	handler, err := New(context.Background(), next, CreateConfig(), "gf-hygiene")
	if err != nil {
		t.Fatalf("New: %v", err)
	}
	rec := httptest.NewRecorder()
	handler.ServeHTTP(rec, req)
	// Result() carries the header snapshot taken when the header was written, so a filter that
	// runs after that moment fails here exactly as it would on the wire.
	return rec.Result()
}

func gamePage() *http.Request {
	return httptest.NewRequest(http.MethodGet, "https://game1.event.example.com/play", nil)
}

// --- Rule 2: framework cookies are stripped from the forwarded request. ---

func TestFrameworkCookiesAreStrippedWhileGameCookiesPass(t *testing.T) {
	cases := []struct {
		name    string
		headers []string
		want    []string
	}{
		{
			name:    "session cookie among game cookies",
			headers: []string{"game=abc; " + testSessionCookie + "=jwt; theme=dark"},
			want:    []string{"game=abc; theme=dark"},
		},
		{
			name:    "pre-session cookie among game cookies",
			headers: []string{testPresessionCookie + "=pre; game=abc"},
			want:    []string{"game=abc"},
		},
		{
			name:    "a planted duplicate of the session cookie",
			headers: []string{testSessionCookie + "=planted; game=abc; " + testSessionCookie + "=jwt"},
			want:    []string{"game=abc"},
		},
		{
			name:    "the session cookie in a second Cookie field, as HTTP/2 splits them",
			headers: []string{"game=abc", testSessionCookie + "=jwt"},
			want:    []string{"game=abc"},
		},
		{
			name:    "whitespace around the pair",
			headers: []string{"game=abc;   " + testSessionCookie + "=jwt  ;theme=dark"},
			want:    []string{"game=abc; theme=dark"},
		},
		{
			name:    "empty pairs and a nameless pair",
			headers: []string{"game=abc;; " + testSessionCookie + "=jwt; orphan;"},
			want:    []string{"game=abc; orphan"},
		},
	}
	for _, tc := range cases {
		t.Run(tc.name, func(t *testing.T) {
			req := gamePage()
			for _, h := range tc.headers {
				req.Header.Add("Cookie", h)
			}
			req.Header.Set("Accept", "text/html")
			next := &recordingNext{}
			serve(t, next, req)
			if strings.Join(next.cookies, "|") != strings.Join(tc.want, "|") {
				t.Errorf("forwarded Cookie = %q, want %q", next.cookies, tc.want)
			}
			if accept := next.header.Get("Accept"); accept != "text/html" {
				t.Errorf("forwarded Accept = %q, want the request's own", accept)
			}
		})
	}
}

func TestOnlyFrameworkCookiesLeaveNoCookieHeader(t *testing.T) {
	req := gamePage()
	req.Header.Set("Cookie", testSessionCookie+"=jwt; "+testPresessionCookie+"=pre")
	next := &recordingNext{}
	serve(t, next, req)
	if len(next.cookies) != 0 {
		t.Errorf("forwarded Cookie = %q, want no Cookie field", next.cookies)
	}
}

func TestGameCookiesAloneAreForwardedUntouched(t *testing.T) {
	// Byte for byte, spacing included: the plugin rewrites the field only when it removes
	// something, so a game sees its own cookies exactly as the browser sent them.
	req := gamePage()
	req.Header.Set("Cookie", "game=abc;theme=dark ;  lang=en")
	next := &recordingNext{}
	serve(t, next, req)
	want := []string{"game=abc;theme=dark ;  lang=en"}
	if strings.Join(next.cookies, "|") != strings.Join(want, "|") {
		t.Errorf("forwarded Cookie = %q, want %q", next.cookies, want)
	}
}

func TestCookiesNamedLikeAFrameworkCookiePass(t *testing.T) {
	// The match is the exact name: a game's cookie that merely contains, extends or differs in
	// case from a framework name is the game's own.
	names := []string{
		"x" + testSessionCookie,
		testSessionCookie + "_x",
		strings.ToUpper(testSessionCookie),
		"gf_session",
		testPresessionCookie + "2",
	}
	for _, name := range names {
		t.Run(name, func(t *testing.T) {
			req := gamePage()
			req.Header.Set("Cookie", name+"=v")
			next := &recordingNext{}
			serve(t, next, req)
			want := []string{name + "=v"}
			if strings.Join(next.cookies, "|") != strings.Join(want, "|") {
				t.Errorf("forwarded Cookie = %q, want %q", next.cookies, want)
			}
		})
	}
}

// --- Rule 5: Set-Cookie with a Domain or a framework name is filtered from the response. ---

func setCookies(res *http.Response) []string {
	var out []string
	for key, values := range res.Header {
		if strings.EqualFold(key, "Set-Cookie") {
			out = append(out, values...)
		}
	}
	return out
}

func respondWith(setCookie ...string) func(http.ResponseWriter) {
	return func(rw http.ResponseWriter) {
		for _, v := range setCookie {
			rw.Header().Add("Set-Cookie", v)
		}
		rw.WriteHeader(http.StatusOK)
	}
}

func TestSetCookieWithDomainOrFrameworkNameIsFiltered(t *testing.T) {
	refused := []string{
		"planted=1; Domain=.event.example.com; Path=/",
		"planted=1; Path=/; domain=event.example.com",
		"planted=1; Path=/;  DOMAIN = .event.example.com ; Secure",
		"planted=1; Domain=game1.event.example.com",
		"planted=1; Domain=",
		testSessionCookie + "=forged; Path=/; Secure; HttpOnly",
		testPresessionCookie + "=forged; Path=/; Secure",
		" " + testSessionCookie + " =forged; Path=/",
	}
	for _, v := range refused {
		t.Run(v, func(t *testing.T) {
			res := serve(t, &recordingNext{respond: respondWith(v)}, gamePage())
			if got := setCookies(res); len(got) != 0 {
				t.Errorf("Set-Cookie = %q, want it filtered", got)
			}
		})
	}
}

func TestHostOnlyGameCookiesSurvive(t *testing.T) {
	kept := []string{
		"game=1; Path=/; HttpOnly; Secure; SameSite=Lax",
		"game=1",
		// "Domain" in the cookie's value or in another attribute's value is not the attribute.
		"game=Domain=.event.example.com; Path=/",
		"game=1; Path=/domain=x",
		"x" + testSessionCookie + "=1; Path=/",
		strings.ToUpper(testSessionCookie) + "=1; Path=/",
		"orphan",
	}
	for _, v := range kept {
		t.Run(v, func(t *testing.T) {
			res := serve(t, &recordingNext{respond: func(rw http.ResponseWriter) {
				rw.Header().Set("Content-Type", "text/html")
				respondWith(v)(rw)
			}}, gamePage())
			got := setCookies(res)
			if len(got) != 1 || got[0] != v {
				t.Errorf("Set-Cookie = %q, want exactly %q", got, v)
			}
			if ct := res.Header.Get("Content-Type"); ct != "text/html" {
				t.Errorf("Content-Type = %q, want the game's own", ct)
			}
		})
	}
}

func TestMixedSetCookiesKeepOnlyHostOnlyGameCookiesInOrder(t *testing.T) {
	res := serve(t, &recordingNext{respond: respondWith(
		"a=1; Path=/",
		"planted=1; Domain=.event.example.com",
		"b=2",
		testSessionCookie+"=forged",
		"c=3; HttpOnly",
	)}, gamePage())
	want := []string{"a=1; Path=/", "b=2", "c=3; HttpOnly"}
	if got := setCookies(res); strings.Join(got, "|") != strings.Join(want, "|") {
		t.Errorf("Set-Cookie = %q, want %q", got, want)
	}
}

func TestSetCookieIsFilteredOnAnImplicitStatus(t *testing.T) {
	// A handler that writes the body without WriteHeader commits the header on its first Write.
	res := serve(t, &recordingNext{respond: func(rw http.ResponseWriter) {
		rw.Header().Add("Set-Cookie", "planted=1; Domain=.event.example.com")
		_, _ = rw.Write([]byte("page"))
	}}, gamePage())
	if got := setCookies(res); len(got) != 0 {
		t.Errorf("Set-Cookie = %q, want it filtered", got)
	}
}

func TestSetCookieIsFilteredWhenTheHeaderIsCommittedByAFlush(t *testing.T) {
	res := serve(t, &recordingNext{respond: func(rw http.ResponseWriter) {
		rw.Header().Add("Set-Cookie", "planted=1; Domain=.event.example.com")
		flusher, ok := rw.(http.Flusher)
		if !ok {
			t.Fatal("the ResponseWriter handed to the next handler does not flush")
		}
		flusher.Flush()
	}}, gamePage())
	if got := setCookies(res); len(got) != 0 {
		t.Errorf("Set-Cookie = %q, want it filtered", got)
	}
}

func TestSetCookieUnderANonCanonicalKeyIsFiltered(t *testing.T) {
	// net/http writes a header map's keys as they are stored, so a key set directly in the map
	// reaches the browser in that spelling and is still a Set-Cookie to it.
	res := serve(t, &recordingNext{respond: func(rw http.ResponseWriter) {
		rw.Header()["set-cookie"] = []string{"planted=1; Domain=.event.example.com", "game=1"}
		rw.WriteHeader(http.StatusOK)
	}}, gamePage())
	want := []string{"game=1"}
	if got := setCookies(res); strings.Join(got, "|") != strings.Join(want, "|") {
		t.Errorf("Set-Cookie = %q, want %q", got, want)
	}
}

// --- Rule 6: the whole /internal/ prefix is refused with 404 before forwarding. ---

func TestInternalPrefixIsRefusedBeforeForwarding(t *testing.T) {
	targets := []string{
		// The four lifecycle paths (SDK contract §4.1), and the prefix rather than the four names.
		"/internal/health",
		"/internal/provision",
		"/internal/status",
		"/internal/teardown",
		"/internal/anything/deeper",
		"/internal/",
		// path.Clean takes the trailing slash off "/internal/", so the bare segment is refused too.
		"/internal",
		"/internal/health?probe=1",
		// Case-insensitive.
		"/INTERNAL/health",
		"/Internal/Status",
		// Percent-decoding, once and repeatedly, with a malformed escape left behind on the way.
		"/%69nternal/health",
		"/%49NTERNAL/health",
		"/internal%2fhealth",
		"/internal%2Fhealth",
		"/%2569nternal/health",
		"/%252569nternal/health",
		"/%2569nternal/health%25zz",
		// path.Clean.
		"//internal/health",
		"/./internal/health",
		"/foo/../internal/health",
		"/foo/%2e%2e/internal/health",
		"/%2e/internal/health",
		"/internal/./health",
		// Under the prefix as sent, whatever cleaning makes of it: a server that does not clean
		// sees /internal/ here.
		"/internal/../status",
	}
	for _, target := range targets {
		t.Run(target, func(t *testing.T) {
			next := &recordingNext{}
			res := serve(t, next, httptest.NewRequest(http.MethodGet, target, nil))
			if res.StatusCode != http.StatusNotFound {
				t.Errorf("status = %d, want 404", res.StatusCode)
			}
			if next.called {
				t.Error("the request was forwarded")
			}
		})
	}
}

func TestInternalRequestURIIsRefusedWhateverTheURLSays(t *testing.T) {
	// Traefik's proxies build the upstream path from RequestURI whenever it is set and parses,
	// not from req.URL; a middleware earlier in the chain may have changed one and not the other.
	req := httptest.NewRequest(http.MethodGet, "/internal/health", nil)
	req.URL.Path = "/status"
	req.URL.RawPath = ""
	next := &recordingNext{}
	res := serve(t, next, req)
	if res.StatusCode != http.StatusNotFound {
		t.Errorf("status = %d, want 404", res.StatusCode)
	}
	if next.called {
		t.Error("the request was forwarded")
	}
}

func TestTheURLDecidesWhenRequestURIIsAbsentOrUnparseable(t *testing.T) {
	// Where RequestURI is empty or does not parse, Traefik's proxies forward req.URL's path.
	cases := []struct {
		name       string
		requestURI string
		urlPath    string
		refused    bool
	}{
		{"absent, internal URL", "", "/internal/health", true},
		{"absent, game URL", "", "/status", false},
		{"unparseable, internal URL", "/%zz", "/internal/health", true},
		{"unparseable, game URL", "/%zz", "/status", false},
	}
	for _, tc := range cases {
		t.Run(tc.name, func(t *testing.T) {
			req := httptest.NewRequest(http.MethodGet, "/", nil)
			req.RequestURI = tc.requestURI
			req.URL.Path = tc.urlPath
			next := &recordingNext{}
			res := serve(t, next, req)
			if tc.refused && (res.StatusCode != http.StatusNotFound || next.called) {
				t.Errorf("status = %d, forwarded = %v; want 404 and not forwarded", res.StatusCode, next.called)
			}
			if !tc.refused && (res.StatusCode != http.StatusOK || !next.called) {
				t.Errorf("status = %d, forwarded = %v; want forwarded", res.StatusCode, next.called)
			}
		})
	}
}

func TestPathsOutsideTheInternalPrefixPass(t *testing.T) {
	targets := []string{
		"/status",
		"/health",
		"/provision",
		"/",
		"/internals",
		"/internal-docs",
		"/internalx/health",
		"/api/internal/health",
		"/game/internal/status",
		"/%69nternals",
	}
	for _, target := range targets {
		t.Run(target, func(t *testing.T) {
			next := &recordingNext{}
			res := serve(t, next, httptest.NewRequest(http.MethodGet, target, nil))
			if !next.called {
				t.Error("the request was not forwarded")
			}
			if res.StatusCode != http.StatusOK {
				t.Errorf("status = %d, want the next handler's 200", res.StatusCode)
			}
		})
	}
}
