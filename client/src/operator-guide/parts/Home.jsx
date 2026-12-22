// Guide home: a live quick view when the context event is on air (§6.9), what needs attention
// now (§20), suggested questions for this page and role (§6.1), and recent conversations.
import {
  Activity, BarChart3, CalendarDays, ChevronRight, ClipboardCheck, KeyRound, LifeBuoy, MonitorPlay,
  PenLine, Radio, ShieldAlert, Users,
} from "lucide-react";
import { AttentionItems } from "./Blocks";

const LIVE_ASK = "How is the broadcast doing?";

// Suggested questions as pastel topic cards (the viewer Guide's design). The question is the
// title and what is sent; the helper line says what the answer will cover. Unknown suggestions
// still render, with a generic icon.
const TOPIC_RULES = [
  [/attention/i, ShieldAlert, "rose", "Blockers, incidents and cases that need you first."],
  [/ready|readiness|conditional|blocking/i, ClipboardCheck, "green", "Gates, blockers and what to fix before going live."],
  [/perform|viewers|analytics|watch time/i, BarChart3, "violet", "Audience, watch time and engagement for your events."],
  [/upcoming|schedule|events\b/i, CalendarDays, "blue", "What is scheduled, and whether each event is ready."],
  [/support|human|ticket|case/i, LifeBuoy, "amber", "Open cases, their status and who is on them."],
  [/access|link|invite|register/i, Users, "blue", "Who can watch, access links and registrations."],
  [/replay|recording|retention|legal hold/i, MonitorPlay, "pink", "Where a recording or replay stands."],
  [/draft|write|reminder/i, PenLine, "violet", "A draft for you to review. Nothing is sent."],
  [/api|key|webhook|developer/i, KeyRound, "amber", "Keys, webhooks and integration health."],
  [/down|status|broadcast|health|stream/i, Activity, "green", "Live health and platform status right now."],
];
const FALLBACK_TONES = ["blue", "pink", "violet", "green", "amber", "rose"];

function topicFor(question, index) {
  const hit = TOPIC_RULES.find(([re]) => re.test(question));
  if (hit) return { Icon: hit[1], tone: hit[2], text: hit[3] };
  return { Icon: Activity, tone: FALLBACK_TONES[index % FALLBACK_TONES.length], text: "Ask Guide and see the sources behind the answer." };
}

function Topics({ questions, onAsk }) {
  return (
    <ul className="og-topics">
      {questions.map((q, i) => {
        const { Icon, tone, text } = topicFor(q, i);
        return (
          <li key={q}>
            <button type="button" className={`og-topic og-tone-card--${tone}`} onClick={() => onAsk(q)}>
              <span className="og-topic-icon"><Icon aria-hidden="true" /></span>
              <span className="og-topic-text">
                <span className="og-topic-title">{q}</span>
                <span className="og-topic-desc">{text}</span>
              </span>
              <span className="og-topic-go" aria-hidden="true"><ChevronRight /></span>
            </button>
          </li>
        );
      })}
    </ul>
  );
}

function RecentList({ items, onOpen }) {
  return (
    <section aria-labelledby="og-recent-h">
      <h3 id="og-recent-h" className="og-section-title">Recent</h3>
      <ul className="og-list">
        {items.map((c) => (
          <li key={c.id}>
            <button type="button" className="og-list-item" onClick={() => onOpen(c.id)}>
              <span className="og-row-label">{c.title}</span>
              {c.event && <span className="og-row-detail">{c.event.title}</span>}
            </button>
          </li>
        ))}
      </ul>
    </section>
  );
}

function Attention({ attention, onAsk, onNavigate }) {
  return (
    <section aria-labelledby="og-attention-h">
      <h3 id="og-attention-h" className="og-section-title">
        What needs attention?
        {attention.count > 0 && <span className="og-count">{attention.count}</span>}
      </h3>
      {attention.items?.length
        ? <AttentionItems items={attention.items} onAsk={onAsk} onNavigate={onNavigate} />
        : <p className="og-muted og-small">Nothing needs your attention right now.</p>}
    </section>
  );
}

function Hero({ kicker, children, lede, features }) {
  return (
    <section className="og-hero" aria-labelledby="og-hero-title">
      <p className="og-eyebrow">{kicker}</p>
      <h2 id="og-hero-title" className="og-hero-title">{children}</h2>
      <p className="og-lede">{lede}</p>
      {features && (
        <ul className="og-features">
          {features.map(({ Icon, tone, label }) => (
            <li key={label}><Icon className={`og-feat-icon og-feat-icon--${tone}`} aria-hidden="true" /><span>{label.split("\n").map((l, i) => (i ? [<br key="br" />, l] : l))}</span></li>
          ))}
        </ul>
      )}
    </section>
  );
}

const FEATURES = [
  { Icon: ClipboardCheck, tone: "pink", label: "Readiness\nat a glance" },
  { Icon: Users, tone: "blue", label: "Audience\n& access" },
  { Icon: Activity, tone: "blue", label: "Live health\n& support" },
];


function LiveQuickView({ event, onAsk }) {
  const degraded = event.status === "degraded";
  return (
    <section className="og-live-quick" aria-labelledby="og-live-h">
      <h3 id="og-live-h" className="og-section-title">
        <Radio size={14} aria-hidden="true" /> {degraded ? "Live · degraded" : "Live now"}
      </h3>
      <p className="og-row-label">{event.title}</p>
      <div className="og-inline-actions">
        <button type="button" className="og-btn og-btn-primary" onClick={() => onAsk(LIVE_ASK, event.id)}>{LIVE_ASK}</button>
        <button type="button" className="og-btn" onClick={() => onAsk("Why are viewers dropping?", event.id)}>Check audience</button>
      </div>
    </section>
  );
}

// Super Admin welcome: the platform at a glance. Each tile is a button that asks the question
// which explains it, so the numbers are never a dead end. Text carries the state, never colour alone.
const STATE_TEXT = { ready: "Healthy", review: "Needs a look", blocked: "Problem", active: "Active", inactive: "Idle" };

function PlatformTile({ tile, onAsk }) {
  return (
    <button type="button" className={`og-tile og-tile-${tile.state}`} onClick={() => onAsk(tile.ask)}
      aria-label={`${tile.label}: ${tile.value}. ${tile.detail}. Ask for details.`}>
      <span className="og-tile-label">{tile.label}</span>
      <span className="og-tile-value">{tile.value}</span>
      <span className="og-tile-detail">{tile.detail}</span>
      <span className="og-tile-state">{STATE_TEXT[tile.state] || ""}</span>
    </button>
  );
}

function PlatformHome({ boot, attention, onAsk, onNavigate, onOpenConversation }) {
  const name = boot?.user?.name?.split(" ")[0];
  return (
    <div className="og-home og-home-platform">
      <section className="og-hero" aria-labelledby="og-hero-title">
        <p className="og-eyebrow">Platform overview</p>
        <h2 id="og-hero-title" className="og-hero-title">
          <span className="og-grad">{name ? `Welcome back, ${name}.` : "Welcome back."}</span>
        </h2>
        <p className="og-lede">Ask about platform health, live events, support and analytics across every organization.</p>
      </section>
      <div className="og-sheet">
        <section aria-label="Platform at a glance">
          <div className="og-tiles">
            {boot.platform.map((t) => <PlatformTile key={t.id} tile={t} onAsk={onAsk} />)}
          </div>
        </section>
        <Attention attention={attention} onAsk={onAsk} onNavigate={onNavigate} />
        {boot.suggestions?.length > 0 && (
          <section aria-labelledby="og-suggest-h">
            <h3 id="og-suggest-h" className="og-section-title">Try asking</h3>
            <Topics questions={boot.suggestions} onAsk={onAsk} />
          </section>
        )}
        {boot.recent?.length > 0 && <RecentList items={boot.recent} onOpen={onOpenConversation} />}
      </div>
    </div>
  );
}

export default function Home({ boot, context, attention, onAsk, onNavigate, onOpenConversation }) {
  if (boot?.platform?.length) {
    return <PlatformHome boot={boot} attention={attention} onAsk={onAsk} onNavigate={onNavigate}
      onOpenConversation={onOpenConversation} />;
  }
  const name = boot?.user?.name?.split(" ")[0];
  const event = context?.event;
  const live = ["live", "degraded"].includes(event?.status);
  const questions = (boot?.suggestions || []).filter((s) => !(live && s === LIVE_ASK));
  return (
    <div className="og-home">
      <Hero
        kicker="Welcome to Zoiko Stream"
        lede="Check readiness, audience access, live health and recordings with your own permissions. Guide shows its sources and asks before it changes anything."
        features={FEATURES}
      >
        <span className="og-hero-line">{name ? `Hello, ${name}.` : "Hello."}</span>
        <br />
        <span className="og-hero-line"><span className="og-grad">What would you like</span> to check?</span>
      </Hero>
      <div className="og-sheet">
        {live && <LiveQuickView event={event} onAsk={onAsk} />}
        <Attention attention={attention} onAsk={onAsk} onNavigate={onNavigate} />
        {questions.length > 0 && (
          <section aria-labelledby="og-suggest-h">
            <h3 id="og-suggest-h" className="og-section-title">Suggested questions</h3>
            <Topics questions={questions} onAsk={onAsk} />
          </section>
        )}
        {boot?.recent?.length > 0 && <RecentList items={boot.recent} onOpen={onOpenConversation} />}
      </div>
    </div>
  );
}
