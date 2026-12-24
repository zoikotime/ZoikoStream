import { lazy, Suspense } from "react";
import { BrowserRouter, Routes, Route, Navigate, Outlet, useLocation } from "react-router-dom";
import { ThemeProvider } from "./theme/ThemeContext";
import { AuthProvider, useAuth } from "./auth/AuthContext";
import { roleHome } from "./auth/roleHome";
import { HAS_ADMIN_CONSOLE, HAS_ORG_CONSOLE, IS_NATIVE } from "./platform";
import NativeShell from "./native/NativeShell";
import ProtectedRoute from "./components/ProtectedRoute";
import { PageSpinner } from "./ui/Spinner";
import RoleRoute from "./components/RoleRoute";
import EventConsoleRoute from "./components/EventConsoleRoute";
import SessionUnreachable from "./components/SessionUnreachable";
import MainLayout from "./layouts/MainLayout";
import OrganizationLayout from "./layouts/OrganizationLayout";
import AdminLayout from "./layouts/AdminLayout";
import Dashboard from "./pages/Dashboard";
import OrganizationDashboard from "./pages/organization/Dashboard";
import OrganizationEvents from "./pages/organization/Events";
import OrganizationRecordings from "./pages/organization/Recordings";
import OrganizationAnalytics from "./pages/organization/Analytics";
import OrganizationBilling from "./pages/organization/Billing";
import OrganizationSettings from "./pages/organization/Settings";
import EventWorkspaceLayout from "./pages/organization/event/EventWorkspaceLayout";
import EventOverview from "./pages/organization/event/EventOverview";
import EventPreparation from "./pages/organization/event/EventPreparation";
import EventAudienceAccess from "./pages/organization/event/EventAudienceAccess";
import EventLiveControl from "./pages/organization/event/EventLiveControl";
import EventReplay from "./pages/organization/event/EventReplay";
import EventInsights from "./pages/organization/event/EventInsights";
import EventActivity from "./pages/organization/event/EventActivity";
import OrganizationHub from "./pages/organization/OrganizationHub";
import SecurityAudit from "./pages/organization/SecurityAudit";
import InviteMembers from "./pages/organization/InviteMembers";
import AuthLayout from "./layouts/AuthLayout";
import Login from "./pages/auth/Login";
import CreateOrganization from "./pages/auth/CreateOrganization";
import ForgotPassword from "./pages/auth/ForgotPassword";
import AcceptInvitation from "./pages/auth/AcceptInvitation";
import VerifyEmail from "./pages/auth/VerifyEmail";
import GoogleCallback from "./pages/auth/GoogleCallback";
import EventRegistration from "./pages/EventRegistration";
import CustomerDelivery from "./pages/CustomerDelivery";
import HostDashboard from "./pages/host/Dashboard";
import EventWatch from "./pages/watch/EventWatch";
import CustomDomainNotFound from "./pages/watch/CustomDomainNotFound";
import { isCustomDomain } from "./utils/hostMode";
import SpeakerBackstage from "./pages/speaker/Backstage";
import Landing from "./pages/Landing";
import MyEvents from "./pages/MyEvents";
import MobileHome from "./pages/mobile/MobileHome";
import Contact from "./pages/Contact";
import Status from "./pages/Status";
import Trust from "./pages/Trust";
import SecurityReport from "./pages/SecurityReport";
import EmailPreferences from "./pages/EmailPreferences";
import PrivacyPolicy from "./pages/PrivacyPolicy";
import PrivacyCenter from "./pages/organization/PrivacyCenter";
import GuideMount from "./guide/GuideMount";
import OperatorGuideMount from "./operator-guide/OperatorGuideMount";
// The full-page public Guide (/guide). Split so the homepage never downloads it.
const GuidePage = /* @__PURE__ */ lazy(() => import("./guide/GuidePage"));

// ── /* @__PURE__ */ on every lazy() below ───────────────────────────────────────────────
// Without it these 29 declarations are top-level FUNCTION CALLS, which Rollup must assume
// have side effects and therefore keeps — chunks and all — even in the mobile build, where
// HAS_CONSOLES is the literal `false` and not one of them can ever render. The annotation
// says the call has none, so when the JSX that referenced it is eliminated the declaration
// goes too, and with it the dynamic import that would have emitted the chunk. Net effect:
// the store build stops carrying ~38 console pages it cannot route to. On the web build
// every one of them IS referenced, so the annotation changes nothing there.
// Super Admin console — code-split as one area. Only super admins can reach /admin/*, so
// shipping these 14 pages (plus their charts and tables) in the main bundle made every
// visitor to the public homepage download them. Same pattern as Home above.
const AdminDashboard = /* @__PURE__ */ lazy(() => import("./pages/admin/Dashboard"));
// The console consolidation's three merged pages. These REPLACE the direct lazy imports
// of Organizations / Users / SystemStatus: each merged page pulls its host in, so the code
// split now happens at the mergedPages boundary rather than per page. Each renders its host page plus the page
// that left the rail, as tabs (see pages/admin/mergedPages.jsx). The moved pages keep their
// own routes below, so every existing link and bookmark still resolves.
const IdentityAccess = /* @__PURE__ */ lazy(() => import("./pages/admin/mergedPages").then((m) => ({ default: m.IdentityAccess })));
const OrganizationsConsole = /* @__PURE__ */ lazy(() => import("./pages/admin/mergedPages").then((m) => ({ default: m.OrganizationsConsole })));
const SystemStatusConsole = /* @__PURE__ */ lazy(() => import("./pages/admin/mergedPages").then((m) => ({ default: m.SystemStatusConsole })));
const LiveEvents = /* @__PURE__ */ lazy(() => import("./pages/admin/LiveEvents"));
const CustomDomains = /* @__PURE__ */ lazy(() => import("./pages/admin/CustomDomains"));
const AdminEventDetail = /* @__PURE__ */ lazy(() => import("./pages/admin/EventDetail"));
const Subscriptions = /* @__PURE__ */ lazy(() => import("./pages/admin/Subscriptions"));
const Analytics = /* @__PURE__ */ lazy(() => import("./pages/admin/Analytics"));
const AuditLogs = /* @__PURE__ */ lazy(() => import("./pages/admin/AuditLogs"));
const PlatformSettings = /* @__PURE__ */ lazy(() => import("./pages/admin/Settings"));
const FeatureFlags = /* @__PURE__ */ lazy(() => import("./pages/admin/FeatureFlags"));
const ReleaseCenter = /* @__PURE__ */ lazy(() => import("./pages/admin/ReleaseCenter"));
const Support = /* @__PURE__ */ lazy(() => import("./pages/admin/Support"));
const Roles = /* @__PURE__ */ lazy(() => import("./pages/admin/Roles"));
const Developers = /* @__PURE__ */ lazy(() => import("./pages/admin/Developers"));
const EventReadiness = /* @__PURE__ */ lazy(() => import("./pages/admin/EventReadiness"));
const AdminMedia = /* @__PURE__ */ lazy(() => import("./pages/admin/Media"));
const TrustSafety = /* @__PURE__ */ lazy(() => import("./pages/admin/Security"));
const AdminGovernance = /* @__PURE__ */ lazy(() => import("./pages/admin/Governance"));
const Commerce = /* @__PURE__ */ lazy(() => import("./pages/admin/Commerce"));
const Infrastructure = /* @__PURE__ */ lazy(() => import("./pages/admin/Infrastructure"));

// Organization console — the eight Build/Operate/Manage pages, code-split for the same reason
// as the admin console above: only org admins reach /organization/*, so shipping them in the
// main bundle made every visitor to the public homepage download them. AppShell already
// provides the Suspense boundary these render inside.
// Organization & Workspaces is split too — it is the only screen carrying framer-motion,
// and eagerly importing it put that library in the bundle every homepage visitor downloads.
const OrganizationProfile = /* @__PURE__ */ lazy(() => import("./pages/organization/Profile"));
const DeveloperPlatform = /* @__PURE__ */ lazy(() => import("./pages/organization/DeveloperPlatform"));
const Credentials = /* @__PURE__ */ lazy(() => import("./pages/organization/Credentials"));
const LiveInputs = /* @__PURE__ */ lazy(() => import("./pages/organization/LiveInputs"));
const StreamingSessions = /* @__PURE__ */ lazy(() => import("./pages/organization/StreamingSessions"));
const PlaybackAccess = /* @__PURE__ */ lazy(() => import("./pages/organization/PlaybackAccess"));
const AudienceAccess = /* @__PURE__ */ lazy(() => import("./pages/organization/AudienceAccess"));
const SupportStatus = /* @__PURE__ */ lazy(() => import("./pages/organization/SupportStatus"));
const SecurityOverview = /* @__PURE__ */ lazy(() => import("./pages/organization/TrustEvidence").then((m) => ({ default: m.SecurityOverview })));
const DataResidency = /* @__PURE__ */ lazy(() => import("./pages/organization/TrustEvidence").then((m) => ({ default: m.DataResidency })));

// ponytail: one placeholder for routes not built yet — replace each with a real page as it lands
function Placeholder({ title }) {
  return (
    <div>
      <h1 className="text-2xl font-bold text-slate-900 dark:text-white">{title}</h1>
      <p className="mt-2 text-sm text-slate-500 dark:text-neutral-400">Coming soon.</p>
    </div>
  );
}

// Send unknown URLs to the user's own dashboard (or login), not a hardcoded page.
// Roles without an app home (viewers) fall through to the public homepage.
function RootRedirect() {
  const { user, loading, unreachable } = useAuth();
  // `loading` is now real (AuthContext validates the token against /auth/me), so this window
  // is a live moment rather than a never-taken branch. A spinner, not null: deciding WHERE to
  // send someone depends on their server-confirmed role, and a blank screen while that
  // resolves reads as a broken page.
  if (loading) return <PageSpinner />;
  if (unreachable) return <SessionUnreachable />;
  if (!user) return <Navigate to="/login" replace />;
  return <Navigate to={roleHome(user.role) || "/"} replace />;
}

// "/" shows the public landing page to visitors and to roles without an app dashboard
// (viewers); logged-in staff/admins go to their dashboard.
function LandingOrDashboard() {
  const { user, loading, unreachable } = useAuth();
  // Only ever true when a token exists (see AuthContext) — a signed-out visitor renders the
  // landing page on the first paint with no spinner and no flash.
  if (loading) return <PageSpinner />;
  // Also only with a token: a held session the server could not confirm yet. The landing
  // page and its Sign in button would read as "you were signed out" — reconnect instead.
  if (unreachable) return <SessionUnreachable />;
  const home = user && roleHome(user.role);
  if (home) return <Navigate to={home} replace />;
  return <Landing />;
}

// The organization dashboard belongs to members of an organization. A Super Admin whose home is
// the platform console goes there instead: this was the one /organization/* page that let them
// in, so an old link or a saved return address opened a console whose every rail item then
// bounced them out of it. Where the build ships no platform console, roleHome IS this page.
function OrganizationHome() {
  const { user } = useAuth();
  const home = roleHome(user?.role);
  if (home !== "/organization/dashboard") return <Navigate to={home} replace />;
  return <Outlet />;
}

// The retired moderator console's URL. Forwards to the host console, carrying ?event=<id>
// through so an old assignment email still opens the RIGHT event rather than the bare
// dashboard. `replace` so the dead URL doesn't sit in the browser's back history.
function LegacyModeratorRedirect() {
  const { search } = useLocation();
  return <Navigate to={`/host/dashboard${search}`} replace />;
}

// Keep old Platform Configuration bookmarks working while the browser route uses the
// canonical page name. Preserve filters/deep-link parameters and avoid a Back-history loop.
function LegacyPlatformSettingsRedirect() {
  const { search, hash } = useLocation();
  return <Navigate to={`/admin/platform-configuration${search}${hash}`} replace />;
}

// Keep existing Usage & Entitlements bookmarks working while using the feature's canonical
// browser route. `/admin/subscriptions` remains the unchanged API path; preserve tab links
// and other URL state when forwarding old page URLs.
function LegacyUsageEntitlementsRedirect() {
  const { search, hash } = useLocation();
  return <Navigate to={`/admin/usage-entitlements${search}${hash}`} replace />;
}

// Keep existing Trust & Safety links working while using the feature's canonical route.
function LegacyTrustSafetyRedirect() {
  const { search, hash } = useLocation();
  return <Navigate to={`/admin/trust-safety${search}${hash}`} replace />;
}

// Super Admin sidebar destinations without a page yet — kept in-layout (Placeholder)
// so the console nav never 404s. Everything else in the sidebar is a real page below.
// The legacy standalone /organization/playback URL. Forwards to the canonical Audience & Access
// hierarchy (/organization/audience/access), preserving query and hash. `replace` avoids back-button loops.
function LegacyPlaybackRedirect() {
  const location = useLocation();
  return (
    <Navigate
      to={{
        pathname: "/organization/audience/access",
        search: location.search,
        hash: location.hash,
      }}
      replace
    />
  );
}

const adminStubs = [];

// Legacy generic dashboard (speaker/viewer land here until they get their own).
const legacyStubs = [
  ["events", "Events"], ["speakers", "Speakers"], ["viewers", "Viewers"],
  ["recordings", "Recordings"], ["analytics", "Analytics"], ["users", "Users"],
  ["invitations", "Invitations"], ["billing", "Billing"], ["settings", "Settings"],
];

// On an organization's ACTIVE custom domain (utils/hostMode.js) the app is the event page and
// nothing else: the server refuses every other route on that hostname, and this router matches
// it, so no platform page (login, dashboards, admin) can render there client-side either.
function CustomDomainApp() {
  return (
    <ThemeProvider>
      <BrowserRouter>
        <AuthProvider>
          <Routes>
            <Route path="/events/:eventId/watch" element={<EventWatch />} />
            <Route path="*" element={<CustomDomainNotFound />} />
          </Routes>
        </AuthProvider>
      </BrowserRouter>
    </ThemeProvider>
  );
}

export default function App() {
  if (isCustomDomain()) return <CustomDomainApp />;
  return (
    <ThemeProvider>
      {/* BrowserRouter wraps AuthProvider (not the other way round) so the provider can
          navigate on logout and on a session that expires mid-visit. Nothing outside
          <Routes> consumes auth, so the swap changes nothing else. */}
      <BrowserRouter>
        <AuthProvider>
          {/* Android's hardware back and its App Links. Inside the router because it
              navigates, inside AuthProvider because a deep link that lands on a guarded
              route must be judged by that route's own guard rather than by a second copy of
              the rule. Renders nothing. On the web build IS_NATIVE is the literal `false`,
              so this branch and the import above it are both eliminated. */}
          {IS_NATIVE && <NativeShell />}
          {/* ZoikoStream Guide, the public website assistant. Renders on eligible public pages
              only, lazy-loads after the page, and renders nothing if it fails or is switched
              off — the site never depends on it. Not shipped in the native app. */}
          {!IS_NATIVE && <GuideMount />}
          {/* Console assistant for signed-in hosts and admins (ZST-UX-GUIDE-001). */}
          {!IS_NATIVE && <OperatorGuideMount />}
          <Routes>
            {/* Public landing page */}
            <Route path="/" element={<LandingOrDashboard />} />

            {/* Public contact form — where the landing page's "Talk to an expert" goes.
                Deliberately NOT behind LandingOrDashboard: a signed-in operator should still
                be able to reach it without being bounced to their dashboard. */}
            <Route path="/contact" element={<Contact />} />

            {/* Public status page. Unauthenticated by design and NOT behind
                LandingOrDashboard: it is what every STS-001..006 email links to, and a
                status page that needs a session is useless during an outage that stops
                people signing in. It also carries the subscription confirm/manage
                links (/status?confirm=..., /status?t=...). */}
            <Route path="/status" element={<Status />} />

            {/* Trust Center and the marketing preference centre. Public and NOT
                behind LandingOrDashboard, for the same reason /status is not: a
                security researcher has no account here, a vendor-security reviewer
                at a prospect does not either, and requiring a login to unsubscribe
                is what makes people report mail as spam instead. Every one of these
                paths is the CTA of an email we send, so a missing route here is a
                dead link in a security advisory. */}
            <Route path="/trust" element={<Trust />} />
            <Route path="/security/report/:reference" element={<SecurityReport />} />
            <Route path="/preferences" element={<EmailPreferences mode="preferences" />} />
            <Route path="/unsubscribe" element={<EmailPreferences mode="unsubscribe" />} />

            {/* Privacy policy — public, and NOT behind LandingOrDashboard. Play requires
                a privacy policy reachable without a login for every app that ships
                (RELEASE.md §5), and a policy behind a sign-in is not one. */}
            <Route path="/privacy" element={<PrivacyPolicy />} />

            {/* ZoikoStream Guide as a full page — public, NOT behind LandingOrDashboard, and
                not shipped in the native app (same as the popup Guide). */}
            {!IS_NATIVE && (
              <Route path="/guide" element={<Suspense fallback={<PageSpinner />}><GuidePage /></Suspense>} />
            )}

            {/* The customer Privacy Center (PRV-001 -> PRV-004). Every privacy email
                links here — the verify link, the status lookup, the export download and
                the subprocessor list. Deliberately OUTSIDE the HAS_CONSOLES gate: a
                requester frequently has no account at all, and a privacy right that
                exists only for signed-in operators is not a right. Also deliberately
                outside the org-state concern on the server side — see routers/privacy.py
                and org_state.PRESERVED_PREFIXES. */}
            <Route path="/organization/privacy" element={<PrivacyCenter />} />
            <Route path="/organization/privacy/requests/:requestId/verify" element={<PrivacyCenter />} />
            <Route path="/organization/privacy/exports/:exportId/download" element={<PrivacyCenter />} />

            {/* Authentication — one login for every role; brand panel shared via AuthLayout.
                All dummy: no API calls. After login, roleHome() picks the dashboard. */}
            <Route element={<AuthLayout />}>
              <Route path="/login" element={<Login />} />
              <Route path="/signup" element={<CreateOrganization />} />
              <Route path="/forgot-password" element={<ForgotPassword />} />
              <Route path="/accept-invite" element={<AcceptInvitation />} />
              {/* IDN-001 — landing page for the emailed verification link. */}
              <Route path="/verify-email" element={<VerifyEmail />} />
              {/* Google sign-in returns here (GOOGLE_REDIRECT_URI = <origin>/auth/google/callback). */}
              <Route path="/auth/google/callback" element={<GoogleCallback />} />
            </Route>

            {/* Public event registration landing (shareable link) */}
            <Route path="/e/:id" element={<EventRegistration />} />

            {/* Controlled customer export / post-event report — token-gated, unauthenticated.
                The recipient is never a platform user (BRD LE-AC-18). */}
            <Route path="/deliveries/:token" element={<CustomerDelivery />} />

            {/* Viewer Portal — attendee watch page from an invite link (public) */}
            <Route path="/events/:eventId/watch" element={<EventWatch />} />

            {/* Host broadcasting studio — standalone full-screen page (own header/sidebar).
                Unauthenticated -> /login; wrong role -> their own home. Assignment to a
                *specific* event is still enforced server-side (canHost/canModerate from
                resolve_ctx) — this only stops an anonymous or wrong-role visitor from ever
                loading the console in the first place.

                The separate moderator console that used to live here is gone: it was never
                more than a second layout over the SAME hook and the SAME
                components/moderation/* widgets the host console already composes as tabs
                (see components/host/HostPanel.jsx), so removing it took no capability with
                it.

                "moderator" stays in this allow-list on purpose, as a TRANSITIONAL entry.
                It is not a capability — this guard only decides who may load the page shell;
                every control inside is gated on canModerate/canHost from the server's
                snapshot, so a legacy moderator sees exactly what resolve_ctx says they may
                do and no more. It is here because roleHome() maps the retired role to this
                same path: dropping it from the list while roleHome points here would make
                RoleRoute redirect the role to a route that rejects it, i.e. an infinite
                redirect loop. Remove BOTH together once the backend's
                retire_moderator_role.py has run everywhere and no `users.role` row carries
                the value. */}
            <Route element={<RoleRoute allow={["host", "moderator", "org_admin", "super_admin"]} />}>
              {/* RoleRoute (outer) answers "may this ACCOUNT use consoles at all".
                  EventConsoleRoute answers the question it cannot: "does this person run
                  THIS event?" — a server-confirmed EventAssignment, checked per event id.
                  Without it a host-persona account reached the Producer Console for an
                  event it had no claim on, read-only, which was the reported bug.

                  There is deliberately no /moderator/dashboard route inside this guard: the
                  separate moderator console was retired (LegacyModeratorRedirect above
                  forwards its old URL here, carrying ?event=<id>), so the host console is
                  the only event console this group protects. */}
              <Route element={<EventConsoleRoute capability={["can_host", "can_moderate"]} />}>
                <Route path="/host/dashboard" element={<HostDashboard />} />
                {/* The same console while its event is live: pages/host/Dashboard.jsx moves
                    between the two URLs as the broadcast starts and ends, without remounting. */}
                <Route path="/host/live/:eventId" element={<HostDashboard />} />
              </Route>
            </Route>

            {/* Compatibility redirect, not a route: assignment-notification emails sent
                before the role was retired still point at /moderator/dashboard?event=<id>,
                and so do bookmarks. Dropping the path outright would send those to the
                catch-all and lose the event id, so this forwards to the host console with
                the query string intact. Deliberately OUTSIDE the RoleRoute above — an
                unauthenticated visitor should be redirected and then asked to sign in by
                that route, which preserves the destination through login (see RoleRoute). */}
            <Route path="/moderator/dashboard" element={<LegacyModeratorRedirect />} />

            {/* Contributor (speaker) backstage — same standalone-page pattern as the host
                console above. Assignment to a *specific* event as a speaker is enforced
                server-side (can_contribute from resolve_ctx); this route gate only stops a
                wrong-role visitor from loading the page shell. */}
            <Route element={<RoleRoute allow={["speaker", "org_admin", "super_admin"]} />}>
              <Route element={<EventConsoleRoute capability="can_contribute" />}>
                <Route path="/speaker/backstage" element={<SpeakerBackstage />} />
              </Route>
            </Route>

            {/* ── THE CONSOLES, AND WHY THE STORE BUILD HAS NONE OF THEM ──────────────────
                Everything inside this gate — the platform console (/admin/*, 21 pages) and
                the organization console (/organization/*, 17) — ships to the WEB build only.

                Not a permission decision. A super admin is still a super admin on a phone,
                and RoleRoute below would say so. It is that these are operator surfaces
                built for a desk: multi-column dashboards, dense tables, stacked modal forms.
                Rendering them at 390px would not produce a worse version of the console, it
                would produce screens nobody can complete a task on — and a Play reviewer
                opening one is a rejection. A route that is honestly absent beats a route
                that renders something broken.

                Billing is the second reason, and it applies to the organization group
                specifically: the upgrade flow hands off to Stripe's hosted checkout, and an
                Android app that sells a subscription through a third-party checkout is
                precisely the shape Google Play's payments policy exists to reject.

                Nothing dead-ends. accountHome() (auth/destination.js) resolves to
                /events/mine in a native build instead of to /organization/dashboard, so the
                catch-all's RootRedirect never aims a console role at a path this build does
                not define — which would otherwise be an infinite redirect loop, not a 404.
                The consoles stay one tap away at WEB_APP_URL, offered by the mobile shell
                rather than hidden. */}
            {HAS_ADMIN_CONSOLE && (
              <>
              {/* Super admin (platform) area */}
              <Route element={<RoleRoute allow={["super_admin"]} />}>
                <Route element={<AdminLayout />}>
                  <Route path="/admin/dashboard" element={<AdminDashboard />} />
                  <Route path="/admin/organizations" element={<OrganizationsConsole />} />
                  <Route path="/admin/custom-domains" element={<CustomDomains />} />
                  <Route path="/admin/live-events" element={<LiveEvents />} />
                  <Route path="/admin/live-events/:eventId" element={<AdminEventDetail />} />
                  <Route path="/admin/users" element={<IdentityAccess />} />
                  <Route path="/admin/usage-entitlements" element={<Subscriptions />} />
                  <Route path="/admin/subscriptions" element={<LegacyUsageEntitlementsRedirect />} />
                  <Route path="/admin/analytics" element={<Analytics />} />
                  <Route path="/admin/audit" element={<AuditLogs />} />
                  <Route path="/admin/platform-configuration" element={<PlatformSettings />} />
                  <Route path="/admin/settings" element={<LegacyPlatformSettingsRedirect />} />
                  <Route path="/admin/status" element={<SystemStatusConsole />} />
                  <Route path="/admin/feature-flags" element={<FeatureFlags />} />
                  <Route path="/admin/releases" element={<ReleaseCenter />} />
                  <Route path="/admin/support" element={<Support />} />
                  {/* Kept after the console consolidation moved these three into tabs on
                      their host page. They are no longer in the rail, but a bookmark, a
                      runbook link or an old deep link must still land somewhere real —
                      dropping the route is the one part of "merging a page" that would
                      actually lose something. */}
                  <Route path="/admin/roles" element={<Roles />} />
                  <Route path="/admin/developers" element={<Developers />} />
                  <Route path="/admin/event-readiness" element={<EventReadiness />} />
                  <Route path="/admin/media" element={<AdminMedia />} />
                  <Route path="/admin/trust-safety" element={<TrustSafety />} />
                  <Route path="/admin/security" element={<LegacyTrustSafetyRedirect />} />
                  <Route path="/admin/governance" element={<AdminGovernance />} />
                  <Route path="/admin/commerce" element={<Commerce />} />
                  <Route path="/admin/infrastructure" element={<Infrastructure />} />
                  {adminStubs.map(([path, title]) => (
                    <Route key={path} path={`/admin/${path}`} element={<Placeholder title={title} />} />
                  ))}
                </Route>
              </Route>
              </>
            )}

            {/* ── THE ORGANIZATION CONSOLE — SHIPS EVERYWHERE ──────────────────────────────
                Gated separately from the platform console above because the two were only
                ever bundled by accident of both being "operator surfaces". This one is what
                an organization owner opens the app for: their events, recordings, members,
                audience, sessions and analytics. Shipping it to the web alone meant an owner
                on a phone got a read-only summary and a link out to a browser — which is
                the platform they already have, one tap further away.

                What made it possible rather than merely desirable: OrganizationLayout's
                shell is already responsive — Sidebar carries a drawer and breakpoints — and
                every endpoint these pages call already authorizes correctly. This is layout
                work on a client that exists, not a second implementation of the console.

                Billing is inside this group and ships with it. Only the CHECKOUT hand-off is
                gated, by SUPPORTS_IN_APP_CHECKOUT — see platform.js. */}
            {HAS_ORG_CONSOLE && (
              <>
              {/* The organization dashboard is open to ANY member of the organization, not
                  just admins — which is what stops the bounce loop that produced the reported
                  bug. When it was admin-only, a host/moderator/speaker/billing_admin/viewer
                  account that asked for it was rejected by RoleRoute and sent to its own
                  accountHome; with the host persona's home being an event console, that landed
                  them in a Producer Console for an event they were not assigned to.

                  It is also what the BACKEND already allows: /organization/overview and
                  /console-state authorize with `get_my_org` (any member), not with
                  require_org_admin, so this closes a gap between the two rather than opening
                  one. Every genuinely admin-only page stays in the admin group below. */}
              <Route element={<ProtectedRoute />}>
                <Route element={<OrganizationHome />}>
                  <Route element={<OrganizationLayout />}>
                    <Route path="/organization/dashboard" element={<OrganizationDashboard />} />
                  </Route>
                </Route>
              </Route>

              {/* Organization admin area */}
              <Route element={<RoleRoute allow={["org_admin"]} />}>
                <Route element={<OrganizationLayout />}>
                  <Route path="/organization/events" element={<OrganizationEvents />} />
                  <Route path="/organization/recordings" element={<OrganizationRecordings />} />
                  <Route path="/organization/analytics" element={<OrganizationAnalytics />} />
                  <Route path="/organization/billing" element={<OrganizationBilling />} />
                  <Route path="/organization/settings" element={<OrganizationSettings />} />
                  <Route path="/organization/users" element={<InviteMembers />} />
                  <Route path="/organization/profile" element={<OrganizationProfile />} />
                  {/* Build */}
                  <Route path="/organization/developers" element={<DeveloperPlatform />} />
                  <Route path="/organization/credentials" element={<Credentials />} />
                  <Route path="/organization/live-inputs" element={<LiveInputs />} />
                  {/* Operate */}
                  <Route path="/organization/sessions" element={<StreamingSessions />} />
                  <Route path="/organization/audience/access" element={<PlaybackAccess />} />
                  <Route path="/organization/playback" element={<LegacyPlaybackRedirect />} />
                  <Route path="/organization/audience" element={<AudienceAccess />} />
                  {/* Manage */}
                  <Route path="/organization/support" element={<SupportStatus />} />
                  {/* Trust & evidence details, opened from the Support & Status cards. */}
                  <Route path="/organization/support/security" element={<SecurityOverview />} />
                  <Route path="/organization/support/data-residency" element={<DataResidency />} />
                  {/* Organization (ZST-UX-NAV-001 §4): the hub, and its Security & audit ledger. */}
                  <Route path="/organization/manage" element={<OrganizationHub />} />
                  <Route path="/organization/security" element={<SecurityAudit />} />
                </Route>

                {/* THE EVENT WORKSPACE (ZST-UX-NAV-001 §6). Same shell, event rail; the event
                    is resolved once by the layout and every section renders inside it. The
                    Overview is the event's own URL, so every existing link to an event lands
                    here, and an old ?tab= link is forwarded to the section that holds it.
                    live/* covers the spec's live/sessions and live/incidents suffixes — both
                    are sections of the one Live Control page. */}
                <Route path="/organization/events/:id" element={<EventWorkspaceLayout />}>
                  <Route index element={<EventOverview />} />
                  <Route path="preparation" element={<EventPreparation />} />
                  <Route path="access" element={<EventAudienceAccess />} />
                  <Route path="live/*" element={<EventLiveControl />} />
                  <Route path="replay" element={<EventReplay />} />
                  <Route path="insights" element={<EventInsights />} />
                  <Route path="activity" element={<EventActivity />} />
                </Route>
              </Route>
              </>
            )}

            {/* ── THE MOBILE HOME ────────────────────────────────────────────────────────
                Native only, and no longer the landing page. It was built when the store
                build had no console to land in: a read-only pulse over /organization/overview
                (which authorizes with get_my_org, so any member may call it) plus a handoff
                to the web.

                The console now ships here, so accountHome() sends an org role to
                /organization/dashboard exactly as it does on the web, and this stays as a
                secondary glance-screen reachable from the nav. Kept rather than deleted
                because it is the one surface in the app designed for a phone first — it
                answers "are we live, what is next" in a single screen with no scrolling,
                which the full dashboard does not.

                Not gated on a console flag any more: it is a native affordance, so IS_NATIVE
                is what it actually depends on. */}
            {IS_NATIVE && (
              <Route element={<ProtectedRoute />}>
                <Route path="/home" element={<MobileHome />} />
              </Route>
            )}

            {/* Legacy generic dashboard for other roles (moved off "/" so the homepage can live there) */}
            {/* Where a host/moderator/speaker PERSONA lands after login. Their account role
                says what they do, not which event they run, so they choose from the events
                they are actually assigned to. */}
            <Route element={<ProtectedRoute />}>
              <Route path="/events/mine" element={<MyEvents />} />
            </Route>

            <Route element={<ProtectedRoute />}>
              <Route element={<MainLayout />}>
                <Route path="/dashboard" element={<Dashboard />} />
                {legacyStubs.map(([path, title]) => (
                  <Route key={path} path={path} element={<Placeholder title={title} />} />
                ))}
              </Route>
            </Route>

            <Route path="*" element={<RootRedirect />} />
          </Routes>
        </AuthProvider>
      </BrowserRouter>
    </ThemeProvider>
  );
}
