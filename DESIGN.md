# DESIGN.md: Minimalist White Graph-First Server Monitor

## Identity & Character
- **Product**: Real-time Linux WSL2 System Telemetry & VirtualBox VM SQLite RPC Monitoring Console
- **Aesthetic Direction**: Swiss Minimalist White meets Windows Task Manager Performance Workbench — pure `#FFFFFF` workspace canvas, quiet `#FAFAFA` sidebar rail, crisp `1px #E4E4E7` hairline dividers, square-grid live `<canvas>` graphs, zero drop shadows, zero decorative gradients.
- **Theme**: Minimalist White Light default (`data-theme="light"`) with an optional Dark mode toggle.
- **UI/UX Pro Max Dials**:
  - **Variance**: 3/10 (Centered, disciplined, grid-aligned minimalism)
  - **Motion**: 2/10 (Subtle 150ms UI transitions; live 2s streaming charts; `prefers-reduced-motion` respected)
  - **Density**: 8/10 (Graph-first telemetry workbench optimized for instant visual scan)

## Color System (Pure White + Crisp Ink + Disciplined Series Accents)
- **Surfaces & Ink (Minimalist White Default)**:
  - Canvas (`--bg-canvas`): `#FFFFFF`
  - Quiet Sidebar Rail (`--bg-sidebar`): `#FAFAFA`
  - Subtle Hover / Track (`--bg-hover`): `#F4F4F5`
  - Hairline Rule (`--border-subtle`): `#E4E4E7`
  - Graph Frame / Control Border (`--border-strong`): `#D4D4D8`
  - Primary Ink (`--text-primary`): `#09090B` (19.9:1 on `#FFFFFF`)
  - Secondary Ink (`--text-secondary`): `#52525B` (7.7:1 on `#FFFFFF`)
  - Muted Ink (`--text-muted`): `#63636B` (5.9:1 on `#FFFFFF`)
- **Series Palette (Distinct hues + line styles, WCAG AA on white)**:
  - CPU: `#0055FF` (Signal Blue, solid line)
  - Memory: `#0F766E` (Deep Slate Teal, solid in focused / dashed in multi-series)
  - Disk: `#18181B` (Graphite Ink, solid in focused / dotted in multi-series)
  - Network RX / TX: `#0284C7` (RX solid) + `#64748B` (TX dashed)
  - VM SQLite RPC: `#15803D` (Connected Emerald) / `#92400E` (Buffering Amber)
  - Alert Threshold Reference: `#DC2626` (dashed threshold rule with text label)

## Typography
- **UI & Headings**: `Plus Jakarta Sans` (weights 400–600), strict sentence case.
- **Telemetry Figures, Axis Scales & Technical Values**: `IBM Plex Mono` (`font-variant-numeric: tabular-nums`).

## Graph-First Architecture
- **Performance Workbench**: Left Task-Manager-style rail with **5 live miniature sparkline graphs** (CPU, Memory, Disk, Network, VM SQLite RPC) paired with a right-hand **Graph Stage** supporting both **Focused Detailed View** (large square-grid graph + alert threshold line + hover crosshair + 4-column spec strip) and **2×2 Live Graphs Grid** (CPU, Memory, Network, VM Ping simultaneously).
- **Overview Bottom Strip**: Proportional **Resource Allocation** bullet-bar panel paired with **Top Processes** featuring subtle inline CPU/RAM utilization bars.
- **Database History Graph**: Full-width multi-series CPU/RAM/Disk historical trend graph above the SQLite snapshot table.
- **Port Checks Latency Graph**: Live horizontal TCP latency bar chart comparing endpoint response times (`ms`).
