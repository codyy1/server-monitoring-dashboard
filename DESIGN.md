# DESIGN.md: WSL2 + VirtualBox VM Server Monitoring Console

## Identity & Character
- **Product**: Real-time Linux WSL2 System Telemetry & VirtualBox VM SQLite RPC Monitoring Console (`OS PROJECT`)
- **Character**: Composed, crisp, instrument-grade (server rack telemetry & Swiss operational tooling)
- **Theme**: Graphite Slate Dark default with a working Daylight Light toggle
- **Dials**:
  - **ENERGY**: 2 (High-clarity operational console with crisp surface hierarchy)
  - **RHYTHM**: 2 (Persistent 256px desktop sidebar + compact 4-up KPI row + asymmetric 1.6fr / 1fr chart-and-table workspace)
  - **MOTION**: 1 (Quick state transitions on color/background/border, zero decorative loops or pulses)

## Color System (Graphite Neutral Ramp + 1 Accent + Semantic Status)
- **Dark Instrument Mode (Default)**:
  - Canvas (`--bg-canvas`): `#0b0e14`
  - Surface / Panel (`--bg-panel`): `#12161f`
  - Elevated Surface (`--bg-elevated`): `#191f2b`
  - Hairline Border (`--border-subtle`): `rgba(255, 255, 255, 0.08)`
  - Primary Text (`--text-primary`): `#eef2f6`
  - Secondary Text (`--text-secondary`): `#9aa5b4`
  - Muted Text (`--text-muted`): `#6b7687`
  - Primary CTA: `#f1f5f9` fill with `#0b0e14` text
  - Accent (`--accent`): `#2dd4bf` (Operational teal for active navigation, CPU series, and focus rings)
- **Light Daylight Mode**:
  - Canvas (`--bg-canvas`): `#f4f6f8`
  - Surface / Panel (`--bg-panel`): `#ffffff`
  - Elevated Surface (`--bg-elevated`): `#edf1f5`
  - Hairline Border (`--border-subtle`): `rgba(15, 23, 42, 0.10)`
  - Primary Text (`--text-primary`): `#0f172a`
  - Secondary Text (`--text-secondary`): `#475569`
  - Muted Text (`--text-muted`): `#64748b`
  - Accent (`--accent`): `#0f766e`
- **Semantic Status Tokens**:
  - Healthy / Connected / Recovered: `#22c55e` (light `#15803d`)
  - Warning / Buffer / Pending: `#f59e0b` (light `#b45309`)
  - Critical / Offline / Error: `#ef4444` (light `#b91c1c`)

## Decision Log
- **Shell**: Moved the 5 navigation tabs and live 3-tier pipeline status into a persistent 256px left sidebar on desktop (collapsing cleanly into a top navigation bar below 960px) so telemetry and charts sit immediately above the fold.
- **Typography**: Clean system UI sans (weights 400–600, sentence case, zero wide-tracked uppercase labels) paired with `tabular-nums` monospace strictly for live figures, IPs, PIDs, latencies, and timestamps.
- **Chart Craft**: HiDPI `<canvas>` (`devicePixelRatio` scaled) with single-hue subtle area fill, crisp dotted gridlines, latest-point markers, and honest empty states when no DB snapshots exist in the selected window.
- **States**: Every table, chart, and connection panel implements explicit Loading, Empty, and Error states with zero invented metrics.
