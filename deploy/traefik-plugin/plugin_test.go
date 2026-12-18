package traefikplugin

import (
	"bufio"
	"context"
	"errors"
	"io"
	"net"
	"net/http"
	"net/http/httptest"
	"net/http/httputil"
	"net/url"
	"strings"
	"testing"
	"time"
)

// The framework's cookies, spelled here independently of the implementation: api-surface.md §2.2
// makes these names contract, and backend/src/gameframework/services/sessions.py sets them.
const (
	testSessionCookie    = "__Secure-gf_session"
	testPresessionCookie = "__Host-gf_presession"
)

// The two modes, as the proxy configuration the backend renders spells them.
const (
	testGameMode      = "game"
	testFrameworkMode = "framework"
)

var modes = []string{testGameMode, testFrameworkMode}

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

func handlerIn(t *testing.T, mode string, next http.Handler) http.Handler {
	t.Helper()
	config := CreateConfig()
	config.Mode = mode
	handler, err := New(context.Background(), next, config, "gf-hygiene")
	if err != nil {
		t.Fatalf("New: %v", err)
	}
	return handler
}

func serveIn(t *testing.T, mode string, next *recordingNext, req *http.Request) *http.Response {
	t.Helper()
	rec := httptest.NewRecorder()
	handlerIn(t, mode, next).ServeHTTP(rec, req)
	// Result() carries the header snapshot taken when the header was written, so a filter that
	// runs after that moment fails here exactly as it would on the wire.
	return rec.Result()
}

// serve is the game mode, the one every rule runs in.
func serve(t *testing.T, next *recordingNext, req *http.Request) *http.Response {
	t.Helper()
	return serveIn(t, testGameMode, next, req)
}

// --- The mode: required, no default. ---

func TestNewRefusesAConfigurationWithoutAKnownMode(t *testing.T) {
	if _, err := New(context.Background(), &recordingNext{}, CreateConfig(), "gf-hygiene"); err == nil {
		t.Error("New accepted the configuration CreateConfig returns: the mode has a default")
	}
	for _, mode := range []string{"", "Game", "FRAMEWORK", "games", "both", " game"} {
		config := CreateConfig()
		config.Mode = mode
		if _, err := New(context.Background(), &recordingNext{}, config, "gf-hygiene"); err == nil {
			t.Errorf("New accepted mode %q", mode)
		}
	}
}

func TestFrameworkModeLeavesTheFrameworksOwnCookiesAlone(t *testing.T) {
	// The framework's routers carry the API's own login: its session cookie arrives on the request
	// and its Set-Cookie, which has a Domain (api-surface.md §2.2), leaves on the response.
	issued := testSessionCookie + "=jwt; Path=/; Domain=.event.example.com; Secure; HttpOnly; SameSite=Lax"
	sent := testSessionCookie + "=jwt; " + testPresessionCookie + "=pre"
	req := httptest.NewRequest(http.MethodPost, "https://event.example.com/api/v1/auth/login", nil)
	req.Header.Set("Cookie", sent)
	next := &recordingNext{respond: respondWith(issued)}
	res := serveIn(t, testFrameworkMode, next, req)
	if strings.Join(next.cookies, "|") != sent {
		t.Errorf("forwarded Cookie = %q, want %q", next.cookies, sent)
	}
	if got := setCookies(res); len(got) != 1 || got[0] != issued {
		t.Errorf("Set-Cookie = %q, want exactly %q", got, issued)
	}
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

// The session binding (api-surface.md §2.2) is one of the framework's cookies: a game neither
// receives it nor sets a cookie of its name.
func TestTheSessionBindingIsAFrameworkCookie(t *testing.T) {
	req := gamePage()
	req.Header.Set("Cookie", "__Host-gf_binding=mac; game=abc")
	next := &recordingNext{respond: respondWith("__Host-gf_binding=forged; Path=/; Secure")}
	res := serve(t, next, req)

	if got := strings.Join(next.cookies, "|"); got != "game=abc" {
		t.Errorf("forwarded Cookie = %q, want %q", got, "game=abc")
	}
	if got := setCookies(res); len(got) != 0 {
		t.Errorf("Set-Cookie = %q, want it filtered", got)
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

// --- Rule 5 on a connection taken over: an upgrade's 101 head is written onto the hijacked
// connection itself, never through WriteHeader, by both of Traefik's proxies. ---

const upgradeRequest = "GET /ws HTTP/1.1\r\nHost: game1.event.example.com\r\n" +
	"Upgrade: echo\r\nConnection: Upgrade\r\n\r\n"

// upgradeHead is a game's 101 with a planted cookie, a forged framework cookie and its own.
const upgradeHead = "HTTP/1.1 101 Switching Protocols\r\n" +
	"Upgrade: echo\r\n" +
	"Connection: Upgrade\r\n" +
	"Set-Cookie: planted=1; Domain=.event.example.com\r\n" +
	"Set-Cookie: game=1; Path=/\r\n" +
	"Set-Cookie: " + testSessionCookie + "=forged; Path=/\r\n" +
	"\r\n"

// hijacking is a handler that takes the connection over as an upgrading proxy does, writes the
// chunks it is given — each its own write, onto the connection itself or through the buffered
// writer — and then echoes what the client sends until the client closes. It closes done on
// return.
func hijacking(t *testing.T, done chan<- struct{}, direct bool, chunks ...string) http.HandlerFunc {
	return func(rw http.ResponseWriter, _ *http.Request) {
		defer close(done)
		conn, brw, err := http.NewResponseController(rw).Hijack()
		if err != nil {
			t.Errorf("hijack: %v", err)
			return
		}
		defer conn.Close()
		for _, chunk := range chunks {
			if direct {
				_, err = conn.Write([]byte(chunk))
			} else if _, err = brw.WriteString(chunk); err == nil {
				err = brw.Flush()
			}
			if err != nil {
				// What the client then reads, or does not, is the assertion.
				return
			}
		}
		_, _ = io.Copy(conn, brw)
	}
}

// send serves handler on a real server and sends the upgrade request over a raw connection.
func send(t *testing.T, handler http.Handler) (net.Conn, *bufio.Reader) {
	t.Helper()
	server := httptest.NewServer(handler)
	t.Cleanup(server.Close)
	conn, err := net.Dial("tcp", server.Listener.Addr().String())
	if err != nil {
		t.Fatal(err)
	}
	t.Cleanup(func() { _ = conn.Close() })
	_ = conn.SetDeadline(time.Now().Add(5 * time.Second))
	if _, err := conn.Write([]byte(upgradeRequest)); err != nil {
		t.Fatal(err)
	}
	return conn, bufio.NewReader(conn)
}

// upgrade sends the upgrade request through handler and returns the 101 the client reads, with
// the connection positioned right after its head.
func upgrade(t *testing.T, handler http.Handler) (*http.Response, net.Conn, *bufio.Reader) {
	t.Helper()
	conn, reader := send(t, handler)
	res, err := http.ReadResponse(reader, nil)
	if err != nil {
		t.Fatalf("reading the response head: %v", err)
	}
	if res.StatusCode != http.StatusSwitchingProtocols {
		t.Fatalf("status = %d, want 101", res.StatusCode)
	}
	return res, conn, reader
}

// echoes checks that the upgraded stream passes both ways, then closes it and waits for the
// handler to return.
func echoes(t *testing.T, conn net.Conn, reader *bufio.Reader, done <-chan struct{}) {
	t.Helper()
	if _, err := conn.Write([]byte("ping")); err != nil {
		t.Fatal(err)
	}
	got := make([]byte, 4)
	if _, err := io.ReadFull(reader, got); err != nil || string(got) != "ping" {
		t.Errorf("echo = %q, %v; want the upgraded stream to pass", got, err)
	}
	_ = conn.Close()
	select {
	case <-done:
	case <-time.After(5 * time.Second):
		t.Error("the handler did not return")
	}
}

func TestTheUpgradeHeadIsFilteredOnTheTakenOverConnection(t *testing.T) {
	for _, direct := range []bool{false, true} {
		name := map[bool]string{false: "through the buffered writer", true: "onto the connection"}[direct]
		t.Run(name, func(t *testing.T) {
			done := make(chan struct{})
			res, conn, reader := upgrade(t, handlerIn(t, testGameMode, hijacking(t, done, direct, upgradeHead)))
			want := []string{"game=1; Path=/"}
			if got := setCookies(res); strings.Join(got, "|") != strings.Join(want, "|") {
				t.Errorf("Set-Cookie = %q, want %q", got, want)
			}
			if got := res.Header.Get("Upgrade"); got != "echo" {
				t.Errorf("Upgrade = %q, want the game's own", got)
			}
			echoes(t, conn, reader, done)
		})
	}
}

func TestAnUpgradeHeadWrittenInPiecesIsFilteredWhole(t *testing.T) {
	// Split inside a header name and inside the blank line that ends the head, with the first
	// bytes of the upgraded stream in the same write as the head's end.
	done := make(chan struct{})
	res, conn, reader := upgrade(t, handlerIn(t, testGameMode, hijacking(t, done, true,
		"H",
		"TTP/1.1 101 Switching Protocols\r\nUpgrade: echo\r\nConnection: Upgrade\r\nSet-Cook",
		"ie: planted=1; Domain=.event.example.com\r\nSet-Cookie: game=1\r\n\r",
		"\nhello",
	)))
	if got := setCookies(res); strings.Join(got, "|") != "game=1" {
		t.Errorf("Set-Cookie = %q, want [game=1]", got)
	}
	got := make([]byte, 5)
	if _, err := io.ReadFull(reader, got); err != nil || string(got) != "hello" {
		t.Errorf("first stream bytes = %q, %v; want hello", got, err)
	}
	echoes(t, conn, reader, done)
}

func TestAnUpgradeHeadsSetCookieIsJudgedWholeWhateverItsSpelling(t *testing.T) {
	// A folded line belongs to the field above it (obs-fold), so a Domain on a continuation line
	// is that Set-Cookie's attribute; a header name is matched in any case.
	done := make(chan struct{})
	res, conn, reader := upgrade(t, handlerIn(t, testGameMode, hijacking(t, done, true,
		"HTTP/1.1 101 Switching Protocols\r\nUpgrade: echo\r\nConnection: Upgrade\r\n"+
			"Set-Cookie: planted=1;\r\n Domain=.event.example.com\r\n"+
			"set-cookie: lower=1; domain=event.example.com\r\n"+
			"SET-COOKIE: "+testPresessionCookie+"=forged\r\n"+
			"Set-Cookie: game=1;\r\n\tPath=/\r\n"+
			"X-Folded: a\r\n b\r\n"+
			"\r\n",
	)))
	if got := setCookies(res); strings.Join(got, "|") != "game=1; Path=/" {
		t.Errorf("Set-Cookie = %q, want [game=1; Path=/]", got)
	}
	if got := res.Header.Get("X-Folded"); got != "a b" {
		t.Errorf("X-Folded = %q, want the folded field kept", got)
	}
	echoes(t, conn, reader, done)
}

func TestAnUpgradeHeadThatNeverEndsReachesTheClientNotAtAll(t *testing.T) {
	// Fail closed: a head larger than net/http's own bound on one is never passed on unfiltered.
	done := make(chan struct{})
	conn, reader := send(t, handlerIn(t, testGameMode, hijacking(t, done, true,
		"HTTP/1.1 101 Switching Protocols\r\nSet-Cookie: planted=1; Domain=.event.example.com\r\n",
		"X-Pad: "+strings.Repeat("a", http.DefaultMaxHeaderBytes)+"\r\n",
		"\r\n",
	)))
	got, err := io.ReadAll(reader)
	if len(got) != 0 {
		t.Errorf("the client read %d bytes (%q…), want none", len(got), got[:min(len(got), 80)])
	}
	if err != nil {
		t.Errorf("read: %v, want the connection closed", err)
	}
	_ = conn.Close()
	<-done
}

func TestHijackIsRefusedWhereTheWriterBelowCannotBeTakenOver(t *testing.T) {
	var err error
	serve(t, &recordingNext{respond: func(rw http.ResponseWriter) {
		_, _, err = http.NewResponseController(rw).Hijack()
	}}, gamePage())
	if !errors.Is(err, http.ErrNotSupported) {
		t.Errorf("Hijack: %v, want http.ErrNotSupported from the writer below", err)
	}
}

func TestAHeadThatCannotBeWrittenIsReportedNotSwallowed(t *testing.T) {
	var err error
	done := make(chan struct{})
	conn, _ := send(t, handlerIn(t, testGameMode, http.HandlerFunc(func(rw http.ResponseWriter, _ *http.Request) {
		defer close(done)
		hijacked, _, hijackErr := http.NewResponseController(rw).Hijack()
		if hijackErr != nil {
			t.Errorf("hijack: %v", hijackErr)
			return
		}
		_ = hijacked.Close()
		_, err = hijacked.Write([]byte(upgradeHead))
	})))
	<-done
	_ = conn.Close()
	if err == nil {
		t.Error("writing the head onto a closed connection reported success")
	}
}

func TestAnUpgradeThroughAReverseProxyGetsItsHeadFiltered(t *testing.T) {
	done := make(chan struct{})
	backend := httptest.NewServer(hijacking(t, done, false, upgradeHead))
	t.Cleanup(backend.Close)
	target, err := url.Parse(backend.URL)
	if err != nil {
		t.Fatal(err)
	}
	res, conn, reader := upgrade(t, handlerIn(t, testGameMode, httputil.NewSingleHostReverseProxy(target)))
	if got := setCookies(res); strings.Join(got, "|") != "game=1; Path=/" {
		t.Errorf("Set-Cookie = %q, want [game=1; Path=/]", got)
	}
	echoes(t, conn, reader, done)
}

func TestAStreamThroughAReverseProxyArrivesFilteredAndAtOnce(t *testing.T) {
	// Server-sent events: the head and the first event reach the client while the game is still
	// streaming, which only a flush through the filter makes happen.
	release := make(chan struct{})
	done := make(chan struct{})
	backend := httptest.NewServer(http.HandlerFunc(func(rw http.ResponseWriter, _ *http.Request) {
		defer close(done)
		rw.Header().Set("Content-Type", "text/event-stream")
		rw.Header().Add("Set-Cookie", "planted=1; Domain=.event.example.com")
		rw.Header().Add("Set-Cookie", "game=1")
		rw.WriteHeader(http.StatusOK)
		_, _ = rw.Write([]byte("data: first\n\n"))
		_ = http.NewResponseController(rw).Flush()
		<-release
	}))
	t.Cleanup(backend.Close)
	target, err := url.Parse(backend.URL)
	if err != nil {
		t.Fatal(err)
	}
	front := httptest.NewServer(handlerIn(t, testGameMode, httputil.NewSingleHostReverseProxy(target)))
	t.Cleanup(front.Close)
	t.Cleanup(func() { <-done })
	t.Cleanup(func() { close(release) })
	client := &http.Client{Timeout: 5 * time.Second}
	res, err := client.Get(front.URL + "/events")
	if err != nil {
		t.Fatalf("the head did not arrive while the game streams: %v", err)
	}
	defer res.Body.Close()
	if got := setCookies(res); strings.Join(got, "|") != "game=1" {
		t.Errorf("Set-Cookie = %q, want [game=1]", got)
	}
	line, err := bufio.NewReader(res.Body).ReadString('\n')
	if err != nil || line != "data: first\n" {
		t.Errorf("first event = %q, %v; want it streamed", line, err)
	}
}

func TestTheFilterUnwrapsToTheWriterBelow(t *testing.T) {
	// What the filter does not answer itself, net/http's ResponseController finds below it.
	var deadline, duplex error
	server := httptest.NewServer(handlerIn(t, testGameMode, http.HandlerFunc(func(rw http.ResponseWriter, _ *http.Request) {
		controller := http.NewResponseController(rw)
		deadline = controller.SetWriteDeadline(time.Now().Add(time.Minute))
		duplex = controller.EnableFullDuplex()
		rw.WriteHeader(http.StatusNoContent)
	})))
	t.Cleanup(server.Close)
	res, err := http.Get(server.URL + "/play")
	if err != nil {
		t.Fatal(err)
	}
	_ = res.Body.Close()
	if deadline != nil || duplex != nil {
		t.Errorf("SetWriteDeadline: %v, EnableFullDuplex: %v; want both to reach the writer below", deadline, duplex)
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
		// A backslash is a slash to a server that reads it as one, sent or decoded.
		`/\internal/health`,
		`/internal\health`,
		`/game\..\internal\status`,
		"/%5cinternal/health",
		"/%5Cinternal%5Chealth",
		"/game%5c..%5cinternal%5cstatus",
		"/%255cinternal/health",
		// NUL anywhere in the path, sent encoded, once or repeatedly — under /internal/ or not.
		"/game/%00",
		"/status%00.html",
		"/game/%2500",
		"/internal%00/health",
	}
	for _, mode := range modes {
		for _, target := range targets {
			t.Run(mode+" "+target, func(t *testing.T) {
				next := &recordingNext{}
				res := serveIn(t, mode, next, httptest.NewRequest(http.MethodGet, target, nil))
				if res.StatusCode != http.StatusNotFound {
					t.Errorf("status = %d, want 404", res.StatusCode)
				}
				if next.called {
					t.Error("the request was forwarded")
				}
			})
		}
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
		// A backslash that, read as a slash, still lands outside the prefix.
		`/game\internal\status`,
		"/game%5cinternal/status",
		"/%5cinternals",
	}
	for _, mode := range modes {
		for _, target := range targets {
			t.Run(mode+" "+target, func(t *testing.T) {
				next := &recordingNext{}
				res := serveIn(t, mode, next, httptest.NewRequest(http.MethodGet, target, nil))
				if !next.called {
					t.Error("the request was not forwarded")
				}
				if res.StatusCode != http.StatusOK {
					t.Errorf("status = %d, want the next handler's 200", res.StatusCode)
				}
			})
		}
	}
}

// --- The callback path on the framework's routers (M3 Task 20, item (d)): games reach it through
// the callback ingress, which forwards to the API directly, so nothing needs it at the edge. ---

// The callback path in the spellings a server behind the proxy could read as it.
var callbackSpellings = []string{
	"/api/v1/callback/solved",
	"/api/v1/callback/solved/",
	"/api/v1/callback/solved?probe=1",
	"/API/V1/CALLBACK/SOLVED",
	"/Api/v1/Callback/Solved",
	"/api/v1/callback/%73olved",
	"/api/v1/callback%2fsolved",
	"/api/v1/callback%2Fsolved",
	"/%61pi/v1/callback/solved",
	"/api/v1/callback/%2573olved",
	"/%252561pi/v1/callback/solved",
	"//api/v1//callback/solved",
	"/api/./v1/callback/solved",
	"/api/v1/x/../callback/solved",
	"/api/v1/%2e%2e/v1/callback/solved",
	"/api/v1/callback/solved/.",
	"/api/v1/callback/solved/x/..",
	// Under the path as sent, whatever cleaning makes of it, as under /internal/.
	"/api/v1/callback/solved/../x",
	`/api\v1\callback\solved`,
	"/api/v1/callback%5csolved",
	"/api/v1%5Ccallback%5Csolved",
	"/api/v1/callback%255csolved",
}

func TestFrameworkModeRefusesTheCallbackPathInEverySpelling(t *testing.T) {
	for _, target := range callbackSpellings {
		for _, method := range []string{http.MethodPost, http.MethodGet} {
			t.Run(method+" "+target, func(t *testing.T) {
				next := &recordingNext{}
				res := serveIn(t, testFrameworkMode, next, httptest.NewRequest(method, target, nil))
				if res.StatusCode != http.StatusNotFound {
					t.Errorf("status = %d, want 404", res.StatusCode)
				}
				if next.called {
					t.Error("the request was forwarded")
				}
			})
		}
	}
}

func TestFrameworkModeRefusesACallbackRequestURIWhateverTheURLSays(t *testing.T) {
	req := httptest.NewRequest(http.MethodPost, "/api/v1/callback/solved", nil)
	req.URL.Path = "/api/v1/auth/session"
	req.URL.RawPath = ""
	next := &recordingNext{}
	res := serveIn(t, testFrameworkMode, next, req)
	if res.StatusCode != http.StatusNotFound || next.called {
		t.Errorf("status = %d, forwarded = %v; want 404 and not forwarded", res.StatusCode, next.called)
	}
}

func TestPathsBesideTheCallbackPathPass(t *testing.T) {
	targets := []string{
		"/api/v1/callback",
		"/api/v1/callback/solvedx",
		"/api/v1/callback/solved-elsewhere",
		"/api/v1/auth/session",
		"/callback/solved",
		"/assets/api/v1/callback/solved",
	}
	for _, target := range targets {
		t.Run(target, func(t *testing.T) {
			next := &recordingNext{}
			serveIn(t, testFrameworkMode, next, httptest.NewRequest(http.MethodPost, target, nil))
			if !next.called {
				t.Error("the request was not forwarded")
			}
		})
	}
}

func TestGameModeForwardsAGamesOwnCallbackPath(t *testing.T) {
	// The path is the framework's API alone: a game's router forwards its own path of that name.
	for _, target := range callbackSpellings {
		t.Run(target, func(t *testing.T) {
			next := &recordingNext{}
			serve(t, next, httptest.NewRequest(http.MethodPost, target, nil))
			if !next.called {
				t.Error("the request was not forwarded")
			}
		})
	}
}

// --- A game's Clear-Site-Data is dropped (E-b-1): its "cookies" directive clears the cookies of
// the whole site, the framework's session included. ---

// clearSiteData are the values of the header that reached the client, under any spelling of it.
func clearSiteData(res *http.Response) []string {
	var out []string
	for key, values := range res.Header {
		if strings.EqualFold(key, "Clear-Site-Data") {
			out = append(out, values...)
		}
	}
	return out
}

func TestGameModeDropsClearSiteData(t *testing.T) {
	for _, value := range []string{`"cookies"`, `"*"`, `"cache", "cookies", "storage"`, `"cache"`} {
		t.Run(value, func(t *testing.T) {
			res := serve(t, &recordingNext{respond: func(rw http.ResponseWriter) {
				rw.Header().Set("Clear-Site-Data", value)
				rw.Header().Set("Content-Type", "text/html")
				rw.WriteHeader(http.StatusOK)
			}}, gamePage())
			if got := clearSiteData(res); len(got) != 0 {
				t.Errorf("Clear-Site-Data = %q, want it dropped", got)
			}
			if ct := res.Header.Get("Content-Type"); ct != "text/html" {
				t.Errorf("Content-Type = %q, want the game's own", ct)
			}
		})
	}
}

func TestGameModeDropsClearSiteDataHoweverTheHeaderIsCommitted(t *testing.T) {
	cases := map[string]func(rw http.ResponseWriter){
		"on an implicit status": func(rw http.ResponseWriter) {
			rw.Header().Set("Clear-Site-Data", `"cookies"`)
			_, _ = rw.Write([]byte("page"))
		},
		"by a flush": func(rw http.ResponseWriter) {
			rw.Header().Set("Clear-Site-Data", `"cookies"`)
			_ = http.NewResponseController(rw).Flush()
		},
		"under a non-canonical key": func(rw http.ResponseWriter) {
			rw.Header()["clear-site-data"] = []string{`"cookies"`}
			rw.WriteHeader(http.StatusOK)
		},
	}
	for name, respond := range cases {
		t.Run(name, func(t *testing.T) {
			res := serve(t, &recordingNext{respond: respond}, gamePage())
			if got := clearSiteData(res); len(got) != 0 {
				t.Errorf("Clear-Site-Data = %q, want it dropped", got)
			}
		})
	}
}

func TestAnUpgradeHeadsClearSiteDataIsDropped(t *testing.T) {
	done := make(chan struct{})
	res, conn, reader := upgrade(t, handlerIn(t, testGameMode, hijacking(t, done, true,
		"HTTP/1.1 101 Switching Protocols\r\nUpgrade: echo\r\nConnection: Upgrade\r\n"+
			"Clear-Site-Data: \"cookies\"\r\n"+
			"clear-site-data: \"*\"\r\n"+
			"CLEAR-SITE-DATA: \"cache\",\r\n \"cookies\"\r\n"+
			"X-Kept: yes\r\n"+
			"\r\n",
	)))
	if got := clearSiteData(res); len(got) != 0 {
		t.Errorf("Clear-Site-Data = %q, want it dropped", got)
	}
	if got := res.Header.Get("X-Kept"); got != "yes" {
		t.Errorf("X-Kept = %q, want the game's own field", got)
	}
	echoes(t, conn, reader, done)
}

func TestFrameworkModeLeavesClearSiteDataAlone(t *testing.T) {
	res := serveIn(t, testFrameworkMode, &recordingNext{respond: func(rw http.ResponseWriter) {
		rw.Header().Set("Clear-Site-Data", `"cookies"`)
		rw.WriteHeader(http.StatusOK)
	}}, httptest.NewRequest(http.MethodPost, "/api/v1/auth/logout", nil))
	if got := clearSiteData(res); len(got) != 1 {
		t.Errorf("Clear-Site-Data = %q, want the framework's own header", got)
	}
}
