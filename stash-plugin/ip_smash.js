/*
 * IP_SMASH - Stash UI plugin.
 *
 * Stash's Content-Security-Policy only allows same-origin connections, so
 * this page cannot fetch the IP_SMASH container's API directly. It uses
 * Stash's own GraphQL (same origin) for library counts, and links out to the
 * app, which is the full status/channel/playlist UI.
 */
(function () {
  "use strict";

  var api = window.PluginApi;
  if (!api) {
    console.error("[ip-smash] window.PluginApi unavailable; UI plugin not loaded.");
    return;
  }

  var React = api.React;
  var h = React.createElement;
  var Fragment = React.Fragment;
  var useState = React.useState;
  var useEffect = React.useEffect;

  var Router = api.libraries.ReactRouterDOM;
  var Bootstrap = api.libraries.Bootstrap;
  var Apollo = api.libraries.Apollo;
  var StashService = api.utils.StashService;

  var Alert = Bootstrap.Alert;
  var Badge = Bootstrap.Badge;
  var Button = Bootstrap.Button;
  var Card = Bootstrap.Card;
  var Col = Bootstrap.Col;
  var Form = Bootstrap.Form;
  var Row = Bootstrap.Row;
  var Spinner = Bootstrap.Spinner;

  var ROUTE = "/ip-smash";
  var STORAGE_KEY = "ip_smash_app_url";
  var DEFAULT_PORT = 8090;

  var gql = Apollo && Apollo.gql;
  if (!gql) {
    console.error("[ip-smash] Apollo Client 'gql' tag is unavailable; UI plugin not loaded.");
    return;
  }

  var STATS_QUERY = gql(
    "query IPSmashStats {" +
      "  total: findScenes(filter: { per_page: 1 }) { count }" +
      "  local: findScenes(" +
      "    scene_filter: { file_count: { value: 0, modifier: GREATER_THAN } }" +
      "    filter: { per_page: 1 }" +
      "  ) { count }" +
      "  studios: findStudios(filter: { per_page: 1 }) { count }" +
      "  groups: findGroups(filter: { per_page: 1 }) { count }" +
      "}"
  );

  function defaultBase() {
    // The container serves plain HTTP on 8090. If it sits behind an HTTPS
    // reverse proxy, the user can paste that URL instead.
    return "http://" + window.location.hostname + ":" + DEFAULT_PORT;
  }

  function savedBase() {
    try {
      var saved = window.localStorage.getItem(STORAGE_KEY);
      if (saved) return saved.replace(/\/+$/, "");
    } catch (e) {
      /* ignore private-mode storage errors */
    }
    return defaultBase();
  }

  async function loadStats() {
    var response = await StashService.getClient().query({
      query: STATS_QUERY,
      fetchPolicy: "network-only",
    });
    var data = response.data || {};
    return {
      total: (data.total || {}).count || 0,
      local: (data.local || {}).count || 0,
      studios: (data.studios || {}).count || 0,
      groups: (data.groups || {}).count || 0,
    };
  }

  function StatRow(props) {
    return h(
      "div",
      { className: "d-flex justify-content-between border-bottom py-1 small" },
      h("span", { className: "text-muted" }, props.label),
      h("span", null, props.value)
    );
  }

  function IPSmashPage() {
    var statsState = useState(null);
    var stats = statsState[0];
    var setStats = statsState[1];
    var loadingState = useState(true);
    var loading = loadingState[0];
    var setLoading = loadingState[1];
    var errorState = useState("");
    var error = errorState[0];
    var setError = errorState[1];
    var baseState = useState(savedBase());
    var base = baseState[0];
    var setBase = baseState[1];
    var inputState = useState(savedBase());
    var input = inputState[0];
    var setInput = inputState[1];

    useEffect(
      function () {
        var cancelled = false;
        setLoading(true);
        loadStats()
          .then(function (next) {
            if (cancelled) return;
            setStats(next);
            setError("");
            setLoading(false);
          })
          .catch(function (err) {
            if (cancelled) return;
            setError(err.message || String(err));
            setLoading(false);
          });
        var timer = window.setInterval(function () {
          loadStats()
            .then(function (next) {
              if (!cancelled) setStats(next);
            })
            .catch(function () {
              /* keep the last known counts */
            });
        }, 60000);
        return function () {
          cancelled = true;
          window.clearInterval(timer);
        };
      },
      []
    );

    function saveBase() {
      var next = (input || "").trim().replace(/\/+$/, "");
      if (!next) {
        setInput(defaultBase());
        return;
      }
      try {
        window.localStorage.setItem(STORAGE_KEY, next);
      } catch (e) {
        /* ignore */
      }
      setBase(next);
    }

    var appUrl = base.replace(/\/+$/, "") + "/";
    var local = stats ? stats.local : 0;
    var total = stats ? stats.total : 0;
    var noLocal = stats && local === 0;

    return h(
      "div",
      { className: "ip-smash-page container-fluid px-3 py-3" },
      h(
        "div",
        { className: "d-flex flex-wrap justify-content-between align-items-start gap-3 mb-3" },
        h(
          "div",
          null,
          h("h1", { className: "h4 mb-1" }, "IP_SMASH"),
          h(
            "div",
            { className: "text-muted" },
            "Live IPTV channels and an XMLTV guide for this Stash library."
          ),
          h(
            "div",
            { className: "d-flex flex-wrap gap-2 mt-2" },
            stats
              ? h(
                  Badge,
                  { bg: local > 0 ? "success" : "warning", className: local > 0 ? "" : "text-dark" },
                  local + " local scenes"
                )
              : null,
            stats
              ? h(Badge, { bg: "secondary" }, stats.studios + " studios")
              : null,
            stats
              ? h(Badge, { bg: "secondary" }, stats.groups + " shows")
              : null,
            h(Badge, { bg: "secondary" }, "v0.6.1")
          )
        ),
        h(
          Button,
          { variant: "primary", href: appUrl, target: "_blank", rel: "noreferrer" },
          "Open IP_SMASH"
        )
      ),
      error
        ? h(
            Alert,
            { variant: "danger" },
            h(Alert.Heading, { className: "h6" }, "Could not read Stash library counts"),
            h("div", { className: "small" }, error)
          )
        : null,
      loading && !stats
        ? h(
            "div",
            { className: "d-flex align-items-center gap-2 text-muted py-4" },
            h(Spinner, { size: "sm", animation: "border" }),
            "Reading Stash library…"
          )
        : null,
      noLocal
        ? h(
            Alert,
            { variant: "warning" },
            h(Alert.Heading, { className: "h6" }, "No local files to stream yet"),
            h(
              "div",
              { className: "small" },
              "Stash has ",
              h("strong", null, total),
              " scenes, but ",
              h("strong", null, local),
              " have a video file on disk. IPTV can only stream local files; " +
                "metadata-only StashDB scenes are not media. Add local files to Stash " +
                "or point IP_SMASH's STASH_URL at the instance that has them."
            )
          )
        : null,
      h(
        Row,
        { className: "g-3" },
        h(
          Col,
          { xs: 12, lg: 7 },
          h(
            Card,
            { className: "mb-3" },
            h(
              Card.Body,
              null,
              h(Card.Title, { className: "h6" }, "Open the IPTV server"),
              h(
                "p",
                { className: "text-muted small" },
                "The playlist, XMLTV guide and channel list live in the IP_SMASH " +
                  "Docker container. Stash's security policy blocks this page from " +
                  "calling another origin directly, so this button opens the app in " +
                  "a new tab."
              ),
              h(
                Form.Group,
                { className: "mb-2" },
                h(Form.Label, { className: "small text-muted mb-1" }, "IP_SMASH app URL"),
                h(Form.Control, {
                  size: "sm",
                  value: input,
                  onChange: function (event) {
                    setInput(event.target.value);
                  },
                  onKeyDown: function (event) {
                    if (event.key === "Enter") saveBase();
                  },
                  placeholder: defaultBase(),
                })
              ),
              h(
                "div",
                { className: "d-flex flex-wrap gap-2" },
                h(
                  Button,
                  {
                    size: "sm",
                    variant: "primary",
                    href: appUrl,
                    target: "_blank",
                    rel: "noreferrer",
                  },
                  "Open status page"
                ),
                h(Button, { size: "sm", variant: "outline-secondary", onClick: saveBase }, "Save URL"),
                h(
                  Button,
                  {
                    size: "sm",
                    variant: "outline-secondary",
                    onClick: function () {
                      setInput(defaultBase());
                      try {
                        window.localStorage.removeItem(STORAGE_KEY);
                      } catch (e) {
                        /* ignore */
                      }
                      setBase(defaultBase());
                    },
                  },
                  "Reset"
                )
              ),
              h(
                "p",
                { className: "text-muted small mb-0 mt-3" },
                "Then in the app, copy the ",
                h("strong", null, "playlist"),
                " URL into TiviMate, IPTV Smarters or another M3U player, or use " +
                  "the ",
                h("strong", null, "Xtream Codes"),
                " login shown there. Use a LAN address, not localhost, for a TV " +
                  "on another device."
              )
            )
          )
        ),
        h(
          Col,
          { xs: 12, lg: 5 },
          h(
            Card,
            { className: "mb-3" },
            h(
              Card.Body,
              null,
              h(Card.Title, { className: "h6" }, "This Stash library"),
              h(StatRow, { label: "Local scenes", value: stats ? stats.local : "—" }),
              h(StatRow, { label: "Total scenes", value: stats ? stats.total : "—" }),
              h(StatRow, { label: "Studios", value: stats ? stats.studios : "—" }),
              h(StatRow, { label: "Shows / groups", value: stats ? stats.groups : "—" }),
              h(
                "p",
                { className: "text-muted small mb-0 mt-2" },
                stats
                  ? stats.local > 0
                    ? "These local scenes become live channels in IP_SMASH, grouped by studio and show."
                    : "Only scenes with files on disk can become channels."
                  : "Reading counts from Stash…"
              )
            )
          ),
          h(
            Card,
            null,
            h(
              Card.Body,
              null,
              h(Card.Title, { className: "h6" }, "Start the server"),
              h(
                "pre",
                { className: "ip-smash-code small p-2 rounded mb-2" },
                "cd ip-smash\n" +
                  "cp .env.example .env\n" +
                  "# set STASH_URL and IPTV_TOKEN\n" +
                  "docker compose up -d --build"
              ),
              h(
                "p",
                { className: "text-muted small mb-0" },
                "The container is named ",
                h("code", null, "IP_SMASH"),
                " and listens on port ",
                h("code", null, "8090"),
                ". It needs ",
                h("code", null, "host.docker.internal:9999"),
                " (or your Stash service name) rather than localhost."
              )
            )
          )
        )
      ),
      h(
        "div",
        { className: "text-muted small mt-3" },
        "The Stash plugin is the page and link; the Docker app does the streaming."
      )
    );
  }

  api.patch.after("MainNavBar.MenuItems", function () {
    var NavLink = Router.NavLink;
    var result = arguments[arguments.length - 1];
    return h(
      Fragment,
      null,
      result,
      h(
        NavLink,
        { to: ROUTE, className: "nav-link", title: "IPTV channels and guide" },
        "IP_SMASH"
      )
    );
  });

  api.register.route(ROUTE, IPSmashPage);

  console.log("[ip-smash] UI plugin loaded");
})();
