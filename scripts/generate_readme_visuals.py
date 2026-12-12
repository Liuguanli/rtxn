#!/usr/bin/env python3
"""Generate publication-grade widescreen README banners in docs/assets/.

Compiles standalone LaTeX/TikZ diagrams in an isolated temporary directory
using the exact color-blind-safe palette, vector icons, and typography of the
PVLDB Vision paper, then rasterizes them at 320 DPI with pdftoppm.

Outputs:
    docs/assets/rtxn-protocol-walkthrough.png
    docs/assets/rtxn-copilot-integration.png
    docs/assets/rtxn-distributed-outlook.png
"""
from __future__ import annotations

import os
import shutil
import subprocess
import tempfile
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
ASSETS = ROOT / "docs" / "assets"

COMMON_PREAMBLE = r"""\documentclass{article}
\usepackage[paperwidth=22cm,paperheight=14cm,margin=0.4cm]{geometry}
\pagestyle{empty}
\usepackage[T1]{fontenc}
\usepackage{textcomp}
\usepackage{libertine}
\usepackage[varqu]{zi4}
\usepackage{newtxmath}
\usepackage{pifont}
\usepackage{pgfplots}
\pgfplotsset{compat=1.18}
\usetikzlibrary{arrows.meta,positioning,fit,calc,backgrounds,shapes.geometric,matrix}

% Cohesive color-blind-safe editorial palette
\definecolor{cNavy}{HTML}{0F172A}
\definecolor{cSlate}{HTML}{475569}
\definecolor{cBlue}{HTML}{165A8E}
\definecolor{cSky}{HTML}{4599D1}
\definecolor{cGreen}{HTML}{0E7F64}
\definecolor{cOrange}{HTML}{D97706}
\definecolor{cVerm}{HTML}{C03E28}
\definecolor{cPurple}{HTML}{96548A}

\newcommand{\code}[1]{\texttt{#1}}
\newcommand{\rtxn}{\textsc{rtxn}}
\newcommand{\stp}[1]{\textcolor{cBlue}{\ding{\numexpr181+#1\relax}}}
\newcommand{\yes}{\textcolor{cGreen}{\ding{51}}}
\newcommand{\no}{\textcolor{cVerm}{\ding{55}}}
\newcommand{\nw}[1]{\textcolor{cBlue}{\textbf{#1}}}
\newcommand{\st}[1]{\textcolor{cOrange!85!black}{\textbf{#1}}}
\newcommand{\ok}[1]{\textcolor{cGreen!65!black}{\textbf{#1}}}
\newcommand{\tc}[1]{\textcolor{#1}{\ding{108}}~}
\newcommand{\pr}[1]{\textcolor{black!52}{\code{> #1}}}
\newcommand{\vr}[1]{\textcolor{black!55}{#1}}

\tikzset{
  fig/.style={font=\sffamily\fontsize{6.3}{7.2}\selectfont, >={Stealth[length=1.6mm, width=1.2mm]}, line cap=round, line join=round},
  card/.style={draw=black!35, line width=0.5pt, rounded corners=2pt, fill=white, align=center, inner sep=2pt},
  commit/.style={circle, draw=black!80, line width=0.85pt, fill=white, minimum size=0.42cm, inner sep=0pt},
  pics/robot/.style={code={
    \draw[#1, line width=0.6pt] (0,0.19) -- (0,0.26);
    \fill[#1] (0,0.28) circle (0.035);
    \fill[#1, rounded corners=0.8pt] (-0.15,-0.13) rectangle (0.15,0.19);
    \fill[white] (-0.065,0.045) circle (0.034) (0.065,0.045) circle (0.034);
    \fill[white] (-0.06,-0.08) rectangle (0.06,-0.05);
    \fill[#1] (-0.19,-0.03) rectangle (-0.15,0.08) (0.15,-0.03) rectangle (0.19,0.08);
  }},
  pics/robot/.default=black!72,
  pics/person/.style={code={
    \fill[#1] (0,0.16) circle (0.095);
    \fill[#1, rounded corners=1.2pt] (-0.17,-0.15) -- (-0.15,0.01) .. controls (-0.08,0.05) and (0.08,0.05) .. (0.15,0.01) -- (0.17,-0.15) -- cycle;
  }},
  pics/person/.default=cBlue!85!black,
  pics/db/.style={code={
    \fill[#1!80!black] (-0.15,0.10) -- (-0.15,-0.13) arc[start angle=180, end angle=360, x radius=0.15, y radius=0.05] -- (0.15,0.10) -- cycle;
    \fill[#1!45] (0,0.10) ellipse[x radius=0.15, y radius=0.05];
  }},
  pics/db/.default=cBlue,
}
"""

# ---------------------------------------------------------------------------
# Visual 1: Protocol Walkthrough (Paper Figure 3 Style)
# ---------------------------------------------------------------------------
TEX_WALKTHROUGH = COMMON_PREAMBLE + r"""
\begin{document}
\begin{tikzpicture}[fig,
  pane/.style={draw=black!26, fill=white, rounded corners=1.8pt},
  ln/.style={anchor=base west, inner sep=0pt},
  dbop/.style={->, cBlue!82!black, line width=0.95pt},
  commitop/.style={->, cGreen!65!black, line width=1.1pt},
  notifyop/.style={->, cOrange!88!black, line width=0.95pt, densely dashed},
  dbt/.style={matrix of nodes, ampersand replacement=\&, anchor=north west, inner sep=0pt,
    column sep=-\pgflinewidth, row sep=-\pgflinewidth,
    nodes={draw=black!24, fill=white, inner xsep=2.2pt, inner ysep=0pt, minimum height=0.265cm,
      text depth=0.38ex, text height=1.50ex, align=left, font=\sffamily\fontsize{6.2}{7.0}\selectfont},
    row 1/.style={nodes={fill=black!9, font=\sffamily\fontsize{6.2}{7.0}\selectfont\bfseries}}},
  tab/.style={anchor=south west, inner xsep=3.2pt, inner ysep=1.2pt, font=\ttfamily\fontsize{6.2}{7.0}\selectfont\bfseries,
    text=white, fill=cBlue!75!black, rounded corners=1.2pt},
  skip/.style={nodes={text=black!40}},
]
\newcommand{\sqltok}[2]{{\setlength{\fboxsep}{0.9pt}\colorbox{#1}{\strut\ttfamily\fontsize{5.55}{6.4}\selectfont #2}}}
\newcommand{\sqlhdr}[2]{{\setlength{\fboxsep}{0.9pt}\colorbox{#1}{\strut\ttfamily\fontsize{5.55}{6.4}\selectfont\bfseries\textcolor{white}{#2}}}}

% Top Banner Header
\fill[cNavy, rounded corners=3pt] (0,0.92) rectangle (19.16,0.18);
\node[anchor=west, font=\sffamily\fontsize{9.0}{10.2}\selectfont\bfseries, text=white] at (0.22,0.65)
  {How \textsc{rtxn} Works: Non-Blocking Read Tracking, Indexed Delta Notification \& Value-Based CAS Gate};
\node[anchor=west, font=\sffamily\fontsize{6.6}{7.5}\selectfont, text=cSky!25!white] at (0.22,0.36)
  {Project files stay in Git worktrees; a shared SQLite or PostgreSQL control plane tracks version lineage across active sessions and pinned notes.};

% Window (top) and Metadata DB (bottom)
\begin{scope}[on background layer]
  \fill[black!3.8, rounded corners=3pt] (0,0) rectangle (19.16,-3.14);
  \begin{scope}\clip[rounded corners=3pt] (0,0) rectangle (19.16,-3.14); \fill[black!9.5] (0,0) rectangle (19.16,-0.28);\end{scope}
  \draw[black!38, line width=0.5pt, rounded corners=3pt] (0,0) rectangle (19.16,-3.14);
  \fill[cBlue!3.5, rounded corners=3pt] (0,-3.34) rectangle (19.16,-6.18);
  \draw[cBlue!60, line width=0.55pt, rounded corners=3pt] (0,-3.34) rectangle (19.16,-6.18);
\end{scope}

% Window chrome & legend (clean non-overlapping spacing)
\fill[cVerm!50] (0.16,-0.14) circle (0.046); \fill[cOrange!55] (0.30,-0.14) circle (0.046); \fill[cGreen!50] (0.44,-0.14) circle (0.046);
\node[anchor=west, inner sep=0pt] at (0.60,-0.14) {\textbf{Two sessions, private worktrees, with \rtxn{}}};
\node[anchor=west, inner sep=0pt] at (5.65,-0.14) {\nw{blue}: new data \quad \st{orange}: stale \quad \ok{green}: repaired};
\draw[dbop] (11.55,-0.14) -- ++(0.38,0);
\node[anchor=west, inner sep=0pt] at (12.00,-0.14) {DB record / join};
\draw[commitop] (14.15,-0.14) -- ++(0.38,0);
\node[anchor=west, inner sep=0pt] at (14.60,-0.14) {CAS \code{main}};
\draw[notifyop] (16.25,-0.14) -- ++(0.38,0);
\node[anchor=west, inner sep=0pt] at (16.70,-0.14) {live diff notice};

% Two session panes
\draw[pane] (0.10,-0.36) rectangle (9.38,-2.47);
\draw[pane] (9.52,-0.36) rectangle (19.06,-2.47);
\pic[scale=0.88] at (0.31,-0.56) {robot=cBlue!85!black};
\pic[scale=0.88] at (9.73,-0.56) {robot=cOrange!85!black};
\node[ln] at (0.57,-0.62) {\textbf{Session A} \quad \vr{txn \code{A1} (worktree A)}};
\node[ln] at (0.20,-0.90) {\pr{B-tree baseline fixed: rerun benchmark, update abstract}};
\node[ln] at (0.20,-1.18) {\tc{cBlue}\code{Run bench.py}: \code{results.csv} \vr{$r_0\to r_1$}, speedup \nw{1.3$\times$}};
\node[ln] at (0.20,-1.46) {\tc{cBlue}\code{Read}, \code{Write abstract.tex} ``\ldots{} \nw{1.3$\times$} faster than a B-tree.''};
\node[ln] at (0.20,-1.76) {\tc{cGreen!65!black}\code{Commit (C1)}: reads current \yes{} checks pass \yes{} $\to$ CAS \code{main}};

\node[ln] at (9.99,-0.62) {\textbf{Session B} \quad \vr{txn \code{B1} (worktree B)}};
\node[ln] at (9.62,-0.90) {\pr{draft the evaluation section}};
\node[ln] at (9.62,-1.16) {\tc{cOrange!85!black}\code{Read results.csv} \vr{$r_0$, at $S_0$}: speedup \st{2.1$\times$} \stp1};
\node[ln] at (9.62,-1.42) {\tc{cOrange!85!black}\code{Write eval.tex} \vr{$e_0$}: ``Ours is \st{2.1$\times$} faster.''};
\node[ln, fill=cOrange!14, draw=cOrange!85!black, line width=0.45pt, inner xsep=2pt, inner ysep=1.2pt, rounded corners=1.2pt] (nb) at (9.66,-1.72)
  {\stp2~\textbf{\rtxn{} diff}: $S_1$ updates \code{results.csv}, \vr{$r_0\to r_1$}: speedup \nw{1.3$\times$}};
\node[ln] at (9.62,-2.05) {\tc{cGreen!65!black}\code{Refresh}, then \code{Write eval.tex} \vr{$e_0\to e_1$}: ``Ours is \ok{1.3$\times$} faster'' \stp3};
\node[ln] at (9.62,-2.32) {\tc{cGreen!65!black}\code{Commit (C2)}: reads current \yes{} checks pass \yes{}};

% main snapshot timeline
\node[anchor=east, font=\ttfamily\fontsize{6.3}{7.0}\selectfont\bfseries] at (0.62,-2.85) {main};
\node[commit] (s0) at (0.90,-2.85) {$S_0$};
\node[commit] (s1) at (4.60,-2.85) {$S_1$};
\node[commit, draw=cGreen!80!black, fill=cGreen!10] (s2) at (12.15,-2.85) {$S_2$};
\begin{scope}[on background layer]
  \draw[black!78, line width=1.05pt] (s0) -- (s1) -- (s2);
\end{scope}
\node[anchor=west, inner sep=1.5pt, fill=black!3.8, text=black!62] at ([xshift=0.10cm]s0.east) {\code{AGENTS.md} (\code{note}, $r_0$)};
\draw[commitop] (4.60,-2.47) -- (s1.north);
\node[anchor=west, inner sep=1.5pt, fill=black!3.8, text=cGreen!55!black] at ([xshift=0.12cm]s1.east) {A publishes};
\draw[commitop] (12.15,-2.47) -- (s2.north);
\node[anchor=east, inner sep=1.5pt, fill=black!3.8, text=cGreen!55!black] at ([xshift=-0.12cm]s2.west) {B publishes};
\node[anchor=west, inner sep=0pt] at ([xshift=0.16cm]s2.east) {at $S_2$: both say \ok{1.3$\times$} \quad \yes~\textbf{consistent repository}};

% Metadata DB icon & labels
\pic at (0.74,-3.72) {db=cBlue};
\node[font=\sffamily\fontsize{6.3}{7.0}\selectfont\bfseries, align=center] at (0.74,-4.04) {Metadata DB};
\node[anchor=north, text=black!62, align=center, inner sep=0pt, font=\sffamily\fontsize{5.7}{6.4}\selectfont] at (0.74,-4.21)
  {SQLite locally\\or PostgreSQL\\in cloud};
\node[anchor=north, text=cBlue!85!black, align=center, inner sep=0pt, font=\sffamily\fontsize{5.6}{6.3}\selectfont\bfseries] at (0.74,-5.24)
  {Relational \stp2\\[-0.4pt]\normalfont\textcolor{black!55}{(logical SQL)}};

\node[anchor=west, inner sep=0pt] at (2.72,-3.50) {\stp2 \textbf{Notify}: \code{delta} joins \code{read\_set} and \code{txn}};
\node[anchor=west, inner sep=0pt] at (7.45,-3.50) {\stp1 \textbf{Record}: non-blocking row inserts};
\node[anchor=east, inner sep=0pt, text=black!65] at (18.60,-3.50) {\code{B1}: \code{ACTIVE}$\to$\code{REPAIR}, \code{note} (\code{AGENTS.md}): flagged};

% 4 Relational Tables
\matrix (dl) [dbt,
  column 1/.style={nodes={text width=1.38cm}}, column 2/.style={nodes={text width=0.35cm}}, column 3/.style={nodes={text width=0.37cm}},
  row 1 column 1/.style={nodes={fill=cGreen!22, font=\sffamily\fontsize{6.2}{7.0}\selectfont\bfseries}},
  row 1 column 2/.style={nodes={fill=cBlue!10, font=\sffamily\fontsize{6.2}{7.0}\selectfont\bfseries}},
  row 1 column 3/.style={nodes={fill=cBlue!24, font=\sffamily\fontsize{6.2}{7.0}\selectfont\bfseries}},
  row 2 column 1/.style={nodes={fill=cGreen!11}}, row 2 column 2/.style={nodes={fill=cBlue!6}},
  row 2 column 3/.style={nodes={fill=cBlue!18, font=\sffamily\fontsize{6.2}{7.0}\selectfont\bfseries}},
] at (1.50,-3.92) {
  object \& old \& new \\
  \code{results.csv} \& $r_0$ \& $r_1$ \\
  \code{abstract.tex} \& $a_0$ \& $a_1$ \\
};
\node[tab, fill=cBlue!88!black] at (dl.north west) {delta {\normalfont\sffamily\fontsize{5.3}{5.8}\selectfont($S_0\!\to\!S_1$ writes)}};

\matrix (rs) [dbt,
  column 1/.style={nodes={text width=0.66cm}}, column 2/.style={nodes={text width=1.38cm}}, column 3/.style={nodes={text width=0.69cm}},
  row 1 column 1/.style={nodes={fill=cPurple!22, font=\sffamily\fontsize{6.2}{7.0}\selectfont\bfseries}},
  row 1 column 2/.style={nodes={fill=cGreen!22, font=\sffamily\fontsize{6.2}{7.0}\selectfont\bfseries}},
  row 1 column 3/.style={nodes={fill=cSky!28, font=\sffamily\fontsize{6.2}{7.0}\selectfont\bfseries}},
  row 2 column 1/.style={nodes={fill=cPurple!10}}, row 2 column 2/.style={nodes={fill=cGreen!11}}, row 2 column 3/.style={nodes={fill=cSky!18, font=\sffamily\fontsize{6.2}{7.0}\selectfont\bfseries}},
  row 3 column 1/.style={nodes={fill=cPurple!10}}, row 3 column 2/.style={nodes={fill=cGreen!11}}, row 3 column 3/.style={nodes={fill=cSky!18, font=\sffamily\fontsize{6.2}{7.0}\selectfont\bfseries}},
  row 4/.style=skip,
] at (4.68,-3.92) {
  holder \& object \& version \\
  \code{B1} \& \code{results.csv} \& $r_0$ \\
  \code{note} \& \code{results.csv} \& $r_0$ \\
  \code{A1} \& \code{abstract.tex} \& $a_0$ \\
};
\node[tab, fill=cSky!85!black] at (rs.north west) {read\_set};

\matrix (tx) [dbt,
  column 1/.style={nodes={text width=0.66cm}}, column 2/.style={nodes={text width=1.26cm}},
  row 1 column 1/.style={nodes={fill=cPurple!22, font=\sffamily\fontsize{6.2}{7.0}\selectfont\bfseries}},
  row 1 column 2/.style={nodes={fill=cPurple!28, font=\sffamily\fontsize{6.2}{7.0}\selectfont\bfseries}},
  row 2 column 1/.style={nodes={fill=cPurple!10}}, row 2 column 2/.style={nodes={fill=cPurple!16, font=\sffamily\fontsize{6.2}{7.0}\selectfont\bfseries}},
  row 3 column 1/.style={nodes={fill=cPurple!10}}, row 3 column 2/.style={nodes={fill=cPurple!16, font=\sffamily\fontsize{6.2}{7.0}\selectfont\bfseries}},
  row 4/.style=skip,
] at (9.02,-3.92) {
  holder \& state \\
  \code{B1} \& \code{ACTIVE} \\
  \code{note} \& \code{NOTE} \\
  \code{A1} \& \code{COMMITTED} \\
};
\node[tab, fill=cPurple!90!black] at (tx.north west) {txn};

\matrix (nf) [dbt,
  column 1/.style={nodes={text width=0.66cm}}, column 2/.style={nodes={text width=1.36cm}},
  column 3/.style={nodes={text width=0.38cm}}, column 4/.style={nodes={text width=0.38cm}}, column 5/.style={nodes={text width=0.54cm}},
  row 1 column 1/.style={nodes={fill=cPurple!22, font=\sffamily\fontsize{6.2}{7.0}\selectfont\bfseries}},
  row 1 column 2/.style={nodes={fill=cGreen!22, font=\sffamily\fontsize{6.2}{7.0}\selectfont\bfseries}},
  row 1 column 3/.style={nodes={fill=cSky!28, font=\sffamily\fontsize{6.2}{7.0}\selectfont\bfseries}},
  row 1 column 4/.style={nodes={fill=cBlue!24, font=\sffamily\fontsize{6.2}{7.0}\selectfont\bfseries}},
  row 1 column 5/.style={nodes={fill=cOrange!26, font=\sffamily\fontsize{6.2}{7.0}\selectfont\bfseries}},
  row 2/.style={nodes={fill=cOrange!13}}, row 3/.style={nodes={fill=cOrange!13}},
] at (13.68,-3.92) {
  holder \& object \& old \& new \& cause \\
  \code{B1} \& \code{results.csv} \& $r_0$ \& $r_1$ \& $S_1$ \\
  \code{note} \& \code{results.csv} \& $r_0$ \& $r_1$ \& $S_1$ \\
};
\node[tab, fill=cOrange!88!black] at (nf.north west) {notification};

% Join connectors
\draw[cGreen!80!black, line width=0.78pt] (dl-2-3.east) -- (rs-2-1.west);
\draw[cGreen!80!black, line width=0.78pt] (dl-2-3.east) -- (rs-3-1.west);
\draw[black!32, line width=0.55pt, densely dashed] (dl-3-3.east) -- (rs-4-1.west);
\node[anchor=south, inner xsep=1.6pt, inner ysep=0.6pt, fill=cGreen!20, rounded corners=1pt, font=\ttfamily\fontsize{5.6}{6.0}\selectfont\bfseries, text=cGreen!50!black] at ($(dl-1-3.east)!0.5!(rs-1-1.west)+(0,0.03)$) {object};

\draw[cPurple!85!black, line width=0.78pt] (rs-2-3.east) -- (tx-2-1.west);
\draw[cPurple!85!black, line width=0.78pt] (rs-3-3.east) -- (tx-3-1.west);
\draw[black!32, line width=0.55pt, densely dashed] (rs-4-3.east) -- (tx-4-1.west);
\node[anchor=south, inner xsep=1.6pt, inner ysep=0.6pt, fill=cPurple!20, rounded corners=1pt, font=\ttfamily\fontsize{5.6}{6.0}\selectfont\bfseries, text=cPurple!60!black] at ($(rs-1-3.east)!0.5!(tx-1-1.west)+(0,0.03)$) {holder};

\draw[->, cOrange!88!black, line width=0.95pt] (tx.east |- nf-2-1) -- node[above, inner sep=1pt, font=\sffamily\fontsize{5.8}{6.4}\selectfont\bfseries, text=cOrange!65!black] {insert} (nf.west |- nf-2-1);

% Aligned Logical SQL Cards
\tikzset{sqlcard/.style={anchor=north west, align=left, inner xsep=2.4pt, inner ysep=1.9pt,
  minimum height=0.68cm, font=\ttfamily\fontsize{5.45}{6.4}\selectfont, fill=white, line width=0.48pt, rounded corners=1.6pt}}

\node[sqlcard, draw=cBlue!65] (sq1) at (1.50,-5.16) {%
  FROM \sqlhdr{cBlue!88!black}{delta} d\\[1.2pt]
  \textcolor{black!52}{/* S0\textrightarrow S1 writes */}};
\node[sqlcard, draw=cSky!75!black] (sq2) at (3.86,-5.16) {%
  JOIN \sqlhdr{cSky!85!black}{read\_set} r ON \sqltok{cGreen!22}{r.object}=\sqltok{cGreen!22}{d.object}\\[1.2pt]
  \phantom{JOIN }AND \sqltok{cSky!25}{r.version} \textless\textgreater{} \sqltok{cBlue!20}{d.new}};
\node[sqlcard, draw=cPurple!75] (sq3) at (8.04,-5.16) {%
  JOIN \sqlhdr{cPurple!90!black}{txn} t ON \sqltok{cPurple!22}{t.holder}=\sqltok{cPurple!22}{r.holder}\\[1.2pt]
  WHERE \sqltok{cPurple!24}{t.state} IN (\textquotesingle ACTIVE\textquotesingle,\textquotesingle PAUSED\textquotesingle,\textquotesingle REPAIR\textquotesingle,\textquotesingle NOTE\textquotesingle)};
\node[sqlcard, draw=cOrange!80!black] (sq4) at (13.38,-5.16) {%
  INSERT INTO \sqlhdr{cOrange!88!black}{notification}\\[1.2pt]
  SELECT DISTINCT \sqltok{cPurple!20}{r.holder},\sqltok{cGreen!20}{r.object},\sqltok{cSky!25}{r.version},\sqltok{cBlue!20}{d.new},\sqltok{cOrange!22}{\textquotesingle S1\textquotesingle}};

\draw[cBlue!55, densely dotted, line width=0.55pt] (dl.south) -- (dl.south |- sq1.north);
\draw[cSky!70!black, densely dotted, line width=0.55pt] (rs.south) -- (rs.south |- sq2.north);
\draw[cPurple!65, densely dotted, line width=0.55pt] (tx.south) -- (tx.south |- sq3.north);
\draw[cOrange!75!black, densely dotted, line width=0.55pt] (nf.south) -- (nf.south |- sq4.north);
\draw[->, black!48, line width=0.65pt] (sq1.east) -- (sq2.west);
\draw[->, black!48, line width=0.65pt] (sq2.east) -- (sq3.west);
\draw[->, black!48, line width=0.65pt] (sq3.east) -- (sq4.west);

\draw[dbop] (s1.south) -- (4.60,-3.23) -- (1.96,-3.23) -- (1.96,-3.67);
\draw[black!3.8, line width=2.4pt] (9.90,-2.77) -- (9.90,-2.93);
\draw[dbop] (9.90,-2.47) -- (9.90,-3.23) -- (6.50,-3.23) -- (6.50,-3.92);
\draw[notifyop] (nf-2-5.east) -- (18.96,-4.32) -- (18.96,-1.72) -- (nb.east);
\end{tikzpicture}
\end{document}
"""

# ---------------------------------------------------------------------------
# Visual 2: Using rtxn in GitHub Copilot & Claude Code + Live/Replay Results
# ---------------------------------------------------------------------------
TEX_COPILOT = COMMON_PREAMBLE + r"""
\begin{document}
\setlength{\fboxsep}{0.8pt}
\newcommand{\tg}[1]{\colorbox{cBlue!14}{\strut\code{#1}}}
\newcommand{\go}[1]{\textcolor{cGreen!65!black}{\ding{228}\,#1}}
\begin{tikzpicture}[fig,
  tr/.style={anchor=west, inner sep=0pt},
  tl/.style={draw=black!30, line width=0.45pt},
  box/.style={draw=cBlue!70, line width=0.55pt, rounded corners=1.8pt, fill=white, align=left, inner sep=2.4pt, anchor=north west, minimum height=0.66cm},
  sess/.style={card, align=left, anchor=north west, inner sep=2.2pt, minimum height=0.58cm},
  mcp/.style={<->, cBlue, line width=0.85pt},
  hookop/.style={->, cOrange!88!black, line width=0.85pt, densely dashed},
  sqlop/.style={cBlue!78!black, line width=1.05pt},
  gitop/.style={->, cGreen!65!black, line width=1.2pt},
  stagehdr/.style={anchor=north west, minimum height=0.42cm, rounded corners=2pt, inner xsep=5pt, font=\sffamily\fontsize{7.2}{8.0}\selectfont\bfseries, text=white},
]

% Top Banner Header
\fill[cNavy, rounded corners=3pt] (0,0.92) rectangle (18.2,0.18);
\node[anchor=west, font=\sffamily\fontsize{9.2}{10.5}\selectfont\bfseries, text=white] at (0.22,0.65)
  {Using \textsc{rtxn} in GitHub Copilot \& Claude Code: Drop-In Hooks, MCP Gateway \& Verified Benchmarks};
\node[anchor=west, font=\sffamily\fontsize{6.8}{7.8}\selectfont, text=cSky!25!white] at (0.22,0.36)
  {Attach to unmodified coding CLIs via .github/hooks/rtxn.json or MCP with zero prompt changes; SQLite/PostgreSQL coordinates every session.};

% Stage Column Headers (crisp gaps at 5.40..5.62 and 12.52..12.74)
\node[stagehdr, fill=cBlue!90!black, text width=5.18cm] at (0,0) {1\quad Hook Lifecycle (Zero Prompt Edits)};
\node[stagehdr, fill=cGreen!80!black, text width=6.68cm] at (5.62,0) {2\quad GitHub Copilot Runtime \& \textsc{rtxn} Control Plane};
\node[stagehdr, fill=cPurple!90!black, text width=5.24cm] at (12.74,0) {3\quad Live Copilot CLI \& CooperBench Results};

% ==================== COLUMN 1: HOOK LIFECYCLE ====================
\fill[black!2.8, draw=black!22, line width=0.45pt, rounded corners=2.5pt] (0,-0.52) rectangle (5.40,-5.18);

\node[anchor=north west, font=\sffamily\fontsize{6.2}{7.1}\selectfont\bfseries, text=cNavy] at (0.16,-0.64)
  {Drop \code{.github/hooks/rtxn.json} into each worktree:};

% Hook Card 1: sessionStart
\fill[white, draw=cPurple!65, line width=0.5pt, rounded corners=2pt] (0.16,-1.00) rectangle (5.24,-2.18);
\fill[cPurple!88!black, rounded corners=1.2pt] (0.24,-1.09) rectangle (1.82,-1.35);
\node[font=\ttfamily\fontsize{5.6}{6.2}\selectfont\bfseries, text=white] at (1.03,-1.22) {sessionStart};
\node[anchor=east, font=\sffamily\fontsize{5.6}{6.2}\selectfont\bfseries, text=cPurple!85!black] at (5.14,-1.22) {49\,ms median};
\node[anchor=north west, text width=4.86cm, font=\sffamily\fontsize{5.85}{6.8}\selectfont, text=black!82] at (0.24,-1.42)
  {Queries \code{txn} (\code{state=\textquotesingle NOTE\textquotesingle}) before Turn~1: if \code{AGENTS.md} or \code{CLAUDE.md} relies on a replaced file, injects the exact diff into context.};

% Hook Card 2: postToolUse
\fill[white, draw=cOrange!80!black, line width=0.5pt, rounded corners=2pt] (0.16,-2.32) rectangle (5.24,-3.58);
\fill[cOrange!88!black, rounded corners=1.2pt] (0.24,-2.41) rectangle (1.82,-2.67);
\node[font=\ttfamily\fontsize{5.6}{6.2}\selectfont\bfseries, text=white] at (1.03,-2.54) {postToolUse};
\node[anchor=east, font=\sffamily\fontsize{5.6}{6.2}\selectfont\bfseries, text=cOrange!75!black] at (5.14,-2.54) {63\,ms median (3,274 calls)};
\node[anchor=north west, text width=4.86cm, font=\sffamily\fontsize{5.85}{6.8}\selectfont, text=black!82] at (0.24,-2.74)
  {Records read blobs, search matches, and tentative worktree edits without blocking peers; appends pending \code{notification} diffs directly to tool output.};

% Hook Card 3: agentStop
\fill[white, draw=cGreen!80!black, line width=0.5pt, rounded corners=2pt] (0.16,-3.72) rectangle (5.24,-5.04);
\fill[cGreen!80!black, rounded corners=1.2pt] (0.24,-3.81) rectangle (1.82,-4.07);
\node[font=\ttfamily\fontsize{5.6}{6.2}\selectfont\bfseries, text=white] at (1.03,-3.94) {agentStop};
\node[anchor=east, font=\sffamily\fontsize{5.6}{6.2}\selectfont\bfseries, text=cGreen!70!black] at (5.14,-3.94) {C1 / C2 + 2PC CAS Gate};
\node[anchor=north west, text width=4.86cm, font=\sffamily\fontsize{5.85}{6.8}\selectfont, text=black!82] at (0.24,-4.14)
  {Validates recorded reads/bases on \code{main} and runs checks: if stale or failing, blocks stop with diffs for repair; else logs intent \& CAS-advances \code{main}.};

% ==================== COLUMN 2: PAPER FIGURE 7 ARCHITECTURE (NATIVE COORDS, ZERO DISTORTION) ====================
\begin{scope}[shift={(5.62,-0.52)}, font=\sffamily\fontsize{5.7}{6.5}\selectfont]
  % App window (width 6.90cm)
  \fill[black!3.2, rounded corners=3pt] (0,0) rectangle (6.90,-2.84);
  \begin{scope}\clip[rounded corners=3pt] (0,0) rectangle (6.90,-2.84); \fill[black!9.5] (0,0) rectangle (6.90,-0.30);\end{scope}
  \draw[black!40, line width=0.5pt, rounded corners=3pt] (0,0) rectangle (6.90,-2.84);
  \fill[cVerm!48] (0.16,-0.15) circle (0.045); \fill[cOrange!52] (0.30,-0.15) circle (0.045); \fill[cGreen!48] (0.44,-0.15) circle (0.045);
  \node[tr] at (0.60,-0.15) {\textbf{GitHub Copilot app \& CLI}};
  \node[tr, anchor=east] at (6.76,-0.15) {\textcolor{black!62}{\yes{} built \quad *next}};

  % Left tree: ~/.copilot & policy.d
  \node[tr] at (0.12,-0.52) {\code{\textasciitilde/.copilot/}};
  \node[tr] at (0.34,-0.78) {\tg{mcp-config.json} \tg{hooks/}};
  \node[tr] at (0.34,-1.04) {\tg{installed-plugins/} \go{plugin}};
  \node[tr] at (0.12,-1.34) {\code{/etc/github-copilot/policy.d/}};
  \node[tr] at (0.34,-1.60) {\tg{rtxn.json} \go{locked policy}};
  \draw[tl] (0.19,-0.60) |- (0.31,-0.78) (0.19,-0.60) |- (0.31,-1.04);
  \draw[tl] (0.19,-1.42) |- (0.31,-1.60);

  % Sessions A & B (crisp single-line headers, zero hyphenation)
  \foreach \nm/\x in {A/0.12, B/1.82} {
    \node[sess, text width=1.44cm, minimum height=0.58cm] (s\nm) at (\x,-1.96) {\hspace*{0.35cm}\textbf{Session \nm}\\\hspace*{0.35cm}\textcolor{black!60}{worktree}};
    \pic[scale=0.76] at ([shift={(0.20,-0.24)}]s\nm.north west) {robot};
  }
  \node[tr, text=black!55] at (3.35,-2.28) {\dots};

  % Right tree: myproject & protected.git (generous x=3.62)
  \node[tr] at (3.62,-0.52) {\code{myproject/} \textcolor{black!55}{worktree}};
  \node[tr] at (3.84,-0.78) {\code{.github/}};
  \node[tr] at (4.06,-1.04) {\tg{hooks/} \yes{} \textcolor{black!60}{tools \& notes}};
  \node[tr] at (3.84,-1.30) {\code{AGENTS.md} \yes{} \textcolor{black!60}{warn stale}};
  \node[tr] at (3.62,-1.68) {\code{protected.git/} \textcolor{black!55}{bare}};
  \node[tr] at (3.84,-1.96) {\tg{hooks/reference-transaction}};
  \node[tr] at (3.84,-2.24) {\code{refs/rtxn/}* \textcolor{black!55}{explicit refspec}};
  \node[tr] at (3.84,-2.52) {\code{refs/heads/main} \go{merge gate}};
  \draw[tl] (3.69,-0.60) |- (3.81,-0.78) (3.69,-0.60) |- (3.81,-1.30);
  \draw[tl] (3.91,-0.86) |- (4.03,-1.04);
  \draw[tl] (3.69,-1.76) |- (3.81,-1.96) (3.69,-1.76) |- (3.81,-2.24) (3.69,-1.76) |- (3.81,-2.52);

  % Protected dashed boundary around protected.git
  \draw[black!55, densely dashed, line width=0.5pt, rounded corners=2pt] (3.55,-1.52) rectangle (6.80,-2.72);

  % rtxn control plane box (-3.22 to -4.66)
  \fill[cBlue!5.5, rounded corners=3pt] (0,-3.22) rectangle (6.90,-4.66);
  \draw[cBlue!60, line width=0.55pt, rounded corners=3pt] (0,-3.22) rectangle (6.90,-4.66);
  \node[box, text width=1.34cm, minimum height=0.72cm] (gw) at (0.12,-3.36) {\textbf{gateway} \yes\\\textcolor{black!60}{MCP server}};
  \node[box, text width=1.42cm, minimum height=0.72cm, draw=cOrange!88!black] (hk) at (1.76,-3.36) {\textbf{hook adapter} \yes\\\textcolor{black!60}{CLI hooks}};
  \node[box, text width=1.42cm, minimum height=0.72cm] (co) at (3.52,-3.36) {\textbf{coordinator} \yes\\\textcolor{black!60}{tests, then CAS}};
  \node[box, text width=1.52cm, minimum height=0.72cm] (st) at (5.16,-3.36) {\hspace*{0.38cm}\code{txn.db} \yes\\\hspace*{0.38cm}\textcolor{black!60}{SQLite / PG}};
  \pic[scale=0.76] at ([shift={(0.22,-0.35)}]st.north west) {db=cBlue};
  \draw[black!55, densely dashed, line width=0.5pt, rounded corners=2pt] ([shift={(-0.05,0.05)}]gw.north west) rectangle ([shift={(0.05,-0.05)}]st.south east);

  \coordinate (bus) at (0,-4.44);
  \draw[sqlop] (gw.south |- bus) -- (st.south |- bus);
  \foreach \n in {gw, hk, co} \draw[sqlop] (\n.south) -- (\n.south |- bus);
  \draw[sqlop, ->] (st.south |- bus) -- (st.south);
  \node[fill=cBlue!5.5, inner sep=1.2pt, text=cBlue!80!black, font=\sffamily\fontsize{5.8}{6.4}\selectfont\bfseries] at ($(hk.south |- bus)!0.5!(co.south |- bus)$) {SQL};
  \node[anchor=west, inner sep=1pt, text=cBlue!80!black, fill=cBlue!5.5] at ([xshift=0.08cm]bus) {\textbf{\rtxn{}}};

  \draw[mcp] (sA.south) -- (sA.south |- gw.north);
  \node[anchor=west, inner sep=0.5pt, text=cBlue] at ([xshift=0.05cm]sA.south |- 0,-3.02) {MCP};
  \draw[hookop] (sB.south) -- (sB.south |- hk.north);
  \node[anchor=west, inner sep=0.5pt, text=cOrange!88!black] at ([xshift=0.05cm]sB.south |- 0,-3.02) {hook};
  \draw[gitop] (co.north -| 4.55,0) -- (4.55,-2.62);
  \node[anchor=west, inner sep=0.5pt, text=cGreen!55!black] at (4.61,-3.02) {CAS};
\end{scope}

% ==================== COLUMN 3: VERIFIED RESULTS ====================
\fill[black!2.8, draw=black!22, line width=0.45pt, rounded corners=2.5pt] (12.74,-0.52) rectangle (18.20,-5.18);

% Top half: Live Copilot CLI Stale-Publication Bars (braced fractions so '/' is preserved!)
\node[anchor=north west, font=\sffamily\fontsize{6.2}{7.0}\selectfont\bfseries, text=cNavy] at (12.90,-0.64)
  {Live Copilot CLI (4 models $\times$ 3 runs): Stale Outputs $\downarrow$};

\foreach \y/\lbl/\val/\barw/\col in {
  -1.06/{Git worktrees}/{12/12 stale}/2.22/{cVerm!78},
  -1.38/{Merge queue}/{12/12 stale}/2.22/{cPurple!78},
  -1.70/{STORM + CI}/{7/12 stale}/1.30/{cSky!85!black},
  -2.02/{\textbf{\textsc{rtxn} (ours)}}/{\textbf{0/12 stale \yes}}/0.06/{cGreen!85!black}%
} {
  \node[anchor=west, font=\sffamily\fontsize{5.85}{6.5}\selectfont] at (12.92,\y) {\lbl};
  \fill[black!8, rounded corners=1pt] (14.56,{\y-0.11}) rectangle (16.78,{\y+0.11});
  \fill[\col, rounded corners=1pt] (14.56,{\y-0.11}) rectangle ({14.56+\barw},{\y+0.11});
  \node[anchor=west, font=\sffamily\fontsize{5.75}{6.4}\selectfont, text=black!84] at (16.86,\y) {\val};
}
\node[anchor=north west, font=\sffamily\fontsize{5.6}{6.3}\selectfont, text=cGreen!65!black] at (12.92,-2.24)
  {\yes~Cross-session \code{AGENTS.md} note: \textbf{0/12 stale} (\textbf{$-$8 to $-$22\%} credits)};

% Bottom half: CooperBench Makespan Plot (legend cleanly above plot!)
\draw[black!18, line width=0.4pt] (12.90,-2.56) -- (18.04,-2.56);
\node[anchor=north west, font=\sffamily\fontsize{6.2}{7.0}\selectfont\bfseries, text=cNavy] at (12.90,-2.66)
  {CooperBench Replay (199 features, 24,624 runs): Rounds $\downarrow$};

\begin{axis}[
  at={(13.42cm,-4.86cm)}, anchor=south west,
  scale only axis, width=4.36cm, height=1.38cm,
  font=\sffamily\fontsize{5.6}{6.2}\selectfont,
  xtick={2,3,4,6,8}, xticklabels={$k\!=\!2$,3,4,6,8},
  xmin=1.7, xmax=8.3, ymin=0.52, ymax=1.27, ytick={0.6,0.8,1.0,1.2},
  axis lines*=left, axis line style={black!50}, tick style={black!50}, major tick length=1.8pt,
  ymajorgrids, grid style={black!10},
  legend columns=4, legend style={at={(0.48,1.02)}, anchor=south, font=\sffamily\fontsize{5.2}{5.7}\selectfont, draw=none, fill=none, inner sep=0pt, column sep=2.5pt},
]
  \addplot[cVerm, mark=square*, mark size=1.1pt, line width=0.85pt] coordinates {(2,1.16) (3,1.21) (4,1.21) (6,1.17) (8,1.11)};
  \addlegendentry{OCC}
  \addplot[black!65, densely dotted, line width=0.9pt] coordinates {(1.7,1.0) (8.3,1.0)};
  \addlegendentry{Serial}
  \addplot[cPurple, densely dashed, mark=+, mark size=1.6pt, line width=0.85pt] coordinates {(2,0.94) (3,0.91) (4,0.88) (6,0.83) (8,0.82)};
  \addlegendentry{MQ}
  \addplot[cBlue, mark=*, mark size=1.25pt, line width=1.1pt] coordinates {(2,0.83) (3,0.74) (4,0.70) (6,0.65) (8,0.62)};
  \addlegendentry{\textbf{\textsc{rtxn}}}
\end{axis}
\end{tikzpicture}
\end{document}
"""

# ---------------------------------------------------------------------------
# Visual 3: Distributed & Multi-Human/Multi-Agent Collaboration Outlook
# ---------------------------------------------------------------------------
TEX_OUTLOOK = COMMON_PREAMBLE + r"""
\begin{document}
\begin{tikzpicture}[fig,
  zonehdr/.style={anchor=north west, minimum height=0.42cm, rounded corners=2pt, inner xsep=5pt, font=\sffamily\fontsize{7.2}{8.0}\selectfont\bfseries, text=white},
  wcard/.style={fill=white, rounded corners=2pt, line width=0.55pt, anchor=north west},
  dbarrow/.style={->, cBlue!85!black, line width=0.85pt},
  pusharrow/.style={->, cOrange!90!black, line width=0.9pt, densely dashed},
  casarrow/.style={->, cGreen!70!black, line width=1.0pt},
]

% Top Banner Header
\fill[cNavy, rounded corners=3pt] (0,0.92) rectangle (18.2,0.18);
\node[anchor=west, font=\sffamily\fontsize{9.2}{10.5}\selectfont\bfseries, text=white] at (0.22,0.65)
  {Future Horizon: Distributed Multi-Human \& Agent Teams over Cloud Control Planes and Prose Views};
\node[anchor=west, font=\sffamily\fontsize{6.8}{7.8}\selectfont, text=cSky!25!white] at (0.22,0.36)
  {Scaling reactive transactions across developer workstations, autonomous agent fleets, multi-hop prose views $V = (d, D, \Sigma, \tau)$, and branched tables.};

% Three Zone Headers (exact widths matching zone boxes with crisp 0.30cm gaps)
\node[zonehdr, fill=cBlue!90!black, text width=5.13cm] at (0,0) {1\quad Multi-Human \& Agent Teams};
\node[zonehdr, fill=cPurple!90!black, text width=6.48cm] at (5.65,0) {2\quad Cloud Relational Control Plane \& Prose Views};
\node[zonehdr, fill=cGreen!80!black, text width=5.33cm] at (12.65,0) {3\quad Parallel Gate \& Unified Data Plane};

% Zone Backdrops
\begin{scope}[on background layer]
  \fill[cBlue!3.2, draw=cBlue!40, line width=0.45pt, rounded corners=2.5pt] (0,-0.52) rectangle (5.35,-5.88);
  \fill[cPurple!3.2, draw=cPurple!45, line width=0.5pt, rounded corners=2.5pt] (5.65,-0.52) rectangle (12.35,-5.88);
  \fill[cGreen!3.2, draw=cGreen!45, line width=0.45pt, rounded corners=2.5pt] (12.65,-0.52) rectangle (18.20,-5.88);
\end{scope}

% ==================== ZONE 1: HUMANS + AGENT FLEETS ====================
% Host 1: Alice + Copilot Fleet
\draw[wcard, draw=cBlue!65] (0.16,-0.66) rectangle (5.19,-2.28);
\pic[scale=0.80] at (0.42,-0.95) {person=cBlue!85!black};
\pic[scale=0.70] at (0.82,-0.96) {robot=cBlue!75!black};
\pic[scale=0.70] at (1.18,-0.96) {robot=cSky!85!black};
\node[anchor=west, font=\sffamily\fontsize{6.2}{7.0}\selectfont\bfseries, text=cNavy] at (1.44,-0.88) {Host 1: Alice + Copilot \code{/fleet}};
\node[anchor=west, font=\sffamily\fontsize{5.5}{6.1}\selectfont, text=black!58] at (1.44,-1.09) {IDE + parallel Coder \& Tester agents};
\node[anchor=north west, text width=4.78cm, font=\sffamily\fontsize{5.8}{6.7}\selectfont, text=black!84] at (0.26,-1.30)
  {\tc{cBlue}Updates \code{btree.py} \& \code{results.csv} ($r_0\!\to\!r_1$, \nw{1.3$\times$})\\
   \tc{cSky!85!black}OS syscall tracer records runtime shell \& test reads};

% Host 2: Bob + Claude Code / Doc Agent
\draw[wcard, draw=cOrange!80!black] (0.16,-2.44) rectangle (5.19,-4.12);
\pic[scale=0.80] at (0.42,-2.73) {person=cOrange!85!black};
\pic[scale=0.70] at (0.82,-2.74) {robot=cOrange!85!black};
\node[anchor=west, font=\sffamily\fontsize{6.2}{7.0}\selectfont\bfseries, text=cNavy] at (1.10,-2.66) {Host 2: Bob + Doc / Slide Agents};
\node[anchor=west, font=\sffamily\fontsize{5.5}{6.1}\selectfont, text=black!58] at (1.10,-2.87) {Remote laptop drafting \code{eval.tex} \& \code{slides.md}};
\node[anchor=north west, text width=4.78cm, font=\sffamily\fontsize{5.8}{6.7}\selectfont, text=black!84] at (0.26,-3.08)
  {\tc{cOrange!85!black}Receives sub-file push diff ($\pi_{\text{B-tree}}(r_0)\!\neq\!\pi_{\text{B-tree}}(r_1)$)\\
   \tc{cGreen!65!black}\textbf{Prefix replay (\code{RQ1})}: rewinds to $h_{t^\star-1}$, repairs to \ok{1.3$\times$}};

% Cloud Background Maintainer
\draw[wcard, draw=cPurple!70] (0.16,-4.28) rectangle (5.19,-5.74);
\pic[scale=0.76] at (0.44,-4.60) {robot=cPurple!85!black};
\node[anchor=west, font=\sffamily\fontsize{6.2}{7.0}\selectfont\bfseries, text=cNavy] at (0.74,-4.52) {Cloud Fleet: View Maintainer ($\tau$)};
\node[anchor=west, font=\sffamily\fontsize{5.5}{6.1}\selectfont, text=black!58] at (0.74,-4.73) {Background worker when no user session is live};
\node[anchor=north west, text width=4.78cm, font=\sffamily\fontsize{5.8}{6.7}\selectfont, text=black!84] at (0.26,-4.94)
  {\tc{cPurple}Refreshes flagged \code{AGENTS.md} \& docs under policy $\tau$, advancing MVCC GC watermarks (\code{RQ3})};

% ==================== ZONE 2: CLOUD CONTROL PLANE ====================
\draw[wcard, draw=cPurple!75] (5.81,-0.66) rectangle (12.19,-2.16);
\pic[scale=0.82] at (6.12,-0.98) {db=cPurple};
\node[anchor=west, font=\sffamily\fontsize{6.2}{7.0}\selectfont\bfseries, text=cPurple!85!black] at (6.38,-0.88)
  {Cloud PostgreSQL / Lakebase + SQL Ledger};
\node[anchor=west, font=\sffamily\fontsize{5.5}{6.1}\selectfont, text=black!58] at (6.38,-1.09)
  {Cross-host \code{LISTEN/NOTIFY} push + tamper-evident audit log};
\node[anchor=north west, text width=6.10cm, font=\sffamily\fontsize{5.8}{6.7}\selectfont, text=black!84] at (5.93,-1.30)
  {\textbf{Update Independence (\code{RQ4}):} evaluates $\pi_i(v_i) = \pi_i(v_i^{\prime})$ on SQL/CSV/AST projections (\textbf{0 false alarms} on unrelated rows; bounded entailment on prose).};

% Module B: Causal Prefix Replay Timeline (RQ1) — generous clearance!
\draw[wcard, draw=cBlue!65] (5.81,-2.32) rectangle (12.19,-4.02);
\node[anchor=north west, font=\sffamily\fontsize{6.15}{6.9}\selectfont\bfseries, text=cBlue!90!black] at (5.93,-2.42)
  {Causal Prefix Recertification (\code{RQ1}: Lifting C2 $\to$ C1)};
\node[draw=cGreen!75!black, fill=cGreen!10, rounded corners=1.4pt, font=\ttfamily\fontsize{5.4}{6.0}\selectfont, inner sep=2pt] (p1) at (6.48,-3.12) {$e_1 \dots e_{t^\star-1}$};
\node[draw=cGreen!80!black, fill=cGreen!18, rounded corners=1.4pt, font=\ttfamily\fontsize{5.4}{6.0}\selectfont\bfseries, inner sep=2pt] (cut) at (8.05,-3.12) {cut $h_{t^\star-1}$ \yes};
\node[draw=cVerm!75, fill=cVerm!10, densely dashed, rounded corners=1.4pt, font=\ttfamily\fontsize{5.4}{6.0}\selectfont, text=black!55, inner sep=2pt] (old) at (10.24,-2.93) {\st{drop stale $e_{t^\star}(r_0)\dots e_m$}};
\node[draw=cBlue!85!black, fill=cBlue!12, rounded corners=1.4pt, font=\ttfamily\fontsize{5.4}{6.0}\selectfont\bfseries, inner sep=2pt] (rep) at (10.30,-3.34) {replay $e_{t^\star}(r_1)\dots e_m^{\prime}$ \yes};
\draw[->, cGreen!70!black, line width=0.7pt] (p1) -- (cut);
\draw[->, cVerm!70, line width=0.65pt, densely dashed] (cut.east) -- (old.west);
\draw[->, cBlue!85!black, line width=0.8pt] (cut.east) -- (rep.west);
\node[anchor=north west, text width=6.10cm, font=\sffamily\fontsize{5.55}{6.2}\selectfont, text=black!68] at (5.93,-3.60)
  {Purges causal paths from $r_0$ without full OCC restart, saving $t^\star\!-\!1$ valid prefix calls.};

% Module C: Multi-Hop Prose-View Lineage DAG (RQ2, RQ3, RQ5)
\draw[wcard, draw=cOrange!80!black] (5.81,-4.18) rectangle (12.19,-5.74);
\node[anchor=north west, font=\sffamily\fontsize{6.15}{6.9}\selectfont\bfseries, text=cOrange!75!black] at (5.93,-4.28)
  {Transitive Prose-View Lineage $V = (d, D, \Sigma, \tau)$ (\code{RQ2--5})};
\node[draw=cBlue!80!black, fill=cBlue!10, rounded corners=1.6pt, align=center, font=\sffamily\fontsize{5.5}{6.1}\selectfont, inner sep=2.2pt] (v0) at (6.68,-4.92)
  {\code{results.csv}\\{\fontsize{5.0}{5.5}\selectfont source $r_0\!\to\!r_1$}};
\node[draw=cOrange!85!black, fill=cOrange!13, rounded corners=1.6pt, align=center, font=\sffamily\fontsize{5.5}{6.1}\selectfont, inner sep=2.2pt] (v1) at (8.94,-4.92)
  {\code{AGENTS.md} ($V_1$)\\{\fontsize{5.0}{5.5}\selectfont 1-hop view, $\tau_{\text{lazy}}$}};
\node[draw=cPurple!85!black, fill=cPurple!11, rounded corners=1.6pt, align=center, font=\sffamily\fontsize{5.5}{6.1}\selectfont, inner sep=2.2pt] (v2) at (11.18,-4.92)
  {\code{eval.tex}, \code{slides} ($V_2$)\\{\fontsize{5.0}{5.5}\selectfont composed $D_1 \circ D_2$}};
\draw[->, cBlue!85!black, line width=0.8pt] (v0) -- node[above, font=\ttfamily\fontsize{5.3}{5.8}\selectfont] {$\pi_1$} (v1);
\draw[->, cPurple!85!black, line width=0.8pt] (v1) -- node[above, font=\ttfamily\fontsize{5.3}{5.8}\selectfont] {$\pi_2$} (v2);
\node[anchor=north west, text width=6.10cm, font=\sffamily\fontsize{5.5}{6.2}\selectfont, text=black!72] at (5.93,-5.42)
  {Contracts $\Sigma(d,D)$: ref integrity $\Sigma_{\text{ref}}$ $\cdot$ SQL checks $\Sigma_{\text{check}}$ $\cdot$ bounded currency $\tau$.};

% ==================== ZONE 3: PARALLEL GATE & VERSIONED DATA ====================
% Parallel Speculative Merge Gate
\draw[wcard, draw=cGreen!75!black] (12.81,-0.66) rectangle (18.04,-3.18);
\node[anchor=north west, font=\sffamily\fontsize{6.2}{7.0}\selectfont\bfseries, text=cGreen!75!black] at (12.93,-0.78)
  {Speculative Parallel Merge-Queue Gate};
\node[anchor=north west, text width=4.95cm, font=\sffamily\fontsize{5.75}{6.6}\selectfont, text=black!80] at (12.93,-1.04)
  {Validates human PRs \& high-$k$ agent commits in parallel speculation trees with fairness bounds:};
\node[commit, minimum size=0.38cm] (m0) at (13.34,-2.06) {$S_k$};
\node[commit, minimum size=0.38cm, draw=cBlue, fill=cBlue!10] (m1) at (14.72,-2.06) {$S_{k+1}$};
\node[commit, minimum size=0.38cm, draw=cGreen!80!black, fill=cGreen!12] (m2) at (16.10,-2.06) {$S_{k+2}$};
\node[commit, minimum size=0.38cm, draw=cOrange!85!black, fill=cOrange!12] (m3) at (17.48,-2.06) {$S_{k+3}$};
\draw[->, cGreen!70!black, line width=0.8pt] (m0) -- (m1);
\draw[->, cGreen!70!black, line width=0.8pt] (m1) -- (m2);
\draw[->, cGreen!70!black, line width=0.8pt] (m2) -- (m3);
\node[anchor=north west, text width=4.95cm, font=\sffamily\fontsize{5.6}{6.4}\selectfont, text=black!74] at (12.93,-2.44)
  {\yes~Covers human pushes, CI runners \& 64+ agents\\
   \yes~Eliminates single-branch check bottleneck};

% Unified Versioned Data Plane
\draw[wcard, draw=cBlue!70] (12.81,-3.34) rectangle (18.04,-5.74);
\node[anchor=north west, font=\sffamily\fontsize{6.2}{7.0}\selectfont\bfseries, text=cBlue!88!black] at (12.93,-3.46)
  {Unified External Versioned Data Plane};
\fill[cGreen!8, draw=cGreen!55, rounded corners=1.6pt] (12.95,-3.80) rectangle (17.88,-4.64);
\node[anchor=north west, text width=4.70cm, font=\sffamily\fontsize{5.7}{6.5}\selectfont, text=black!85] at (13.06,-3.88)
  {\textbf{Cloud Git Remotes:} protected \code{refs/heads/main} + synced \code{refs/rtxn/*} pinning blobs across distributed \code{git gc}};
\fill[cBlue!8, draw=cBlue!55, rounded corners=1.6pt] (12.95,-4.76) rectangle (17.88,-5.60);
\pic[scale=0.68] at (13.24,-5.18) {db=cBlue};
\node[anchor=north west, text width=4.26cm, font=\sffamily\fontsize{5.7}{6.5}\selectfont, text=black!85] at (13.48,-4.84)
  {\textbf{Branched Data Tables:} Lakebase, OrpheusDB, or Git4Data snapshots under the same 2PC intent protocol};

% Cross-Zone Connectors
\draw[dbarrow] (5.19,-1.45) -- (5.81,-1.45);
\draw[pusharrow] (5.81,-3.18) -- (5.19,-3.18);
\draw[pusharrow] (5.81,-4.95) -- (5.19,-4.95);
\draw[casarrow] (12.19,-1.45) -- (12.81,-1.45);
\draw[dbarrow] (12.19,-4.92) -- (12.81,-4.92);
\end{tikzpicture}
\end{document}
"""


def _render_tex_to_png(tex_source: str, out_png: Path, dpi: int = 320) -> None:
    env = os.environ.copy()
    if Path("/Library/TeX/texbin").is_dir():
        env["PATH"] = "/Library/TeX/texbin:" + env.get("PATH", "")
    pdflatex = shutil.which("pdflatex", path=env["PATH"])
    pdftoppm = shutil.which("pdftoppm", path=env["PATH"])
    if not pdflatex or not pdftoppm:
        raise RuntimeError("pdflatex and pdftoppm are required to build README visuals")

    with tempfile.TemporaryDirectory(prefix="rtxn-vis-") as tmp:
        tmp_dir = Path(tmp)
        tex_file = tmp_dir / "diagram.tex"
        tex_file.write_text(tex_source, encoding="utf-8")
        res = subprocess.run(
            [pdflatex, "-interaction=nonstopmode", "-halt-on-error", "diagram.tex"],
            cwd=tmp_dir, env=env, capture_output=True, text=True,
        )
        if res.returncode != 0:
            raise RuntimeError(f"pdflatex failed for {out_png.name}:\n" + "\n".join(res.stdout.splitlines()[-25:]))
        subprocess.run(
            [pdftoppm, "-png", "-r", str(dpi), "-singlefile", "diagram.pdf", "diagram"],
            cwd=tmp_dir, env=env, check=True, stdout=subprocess.DEVNULL, stderr=subprocess.PIPE,
        )
        from PIL import Image, ImageChops

        im = Image.open(tmp_dir / "diagram.png").convert("RGB")
        bg = Image.new("RGB", im.size, (255, 255, 255))
        bbox = ImageChops.difference(im, bg).getbbox()
        if bbox:
            pad = 22
            x0 = max(0, bbox[0] - pad)
            y0 = max(0, bbox[1] - pad)
            x1 = min(im.width, bbox[2] + pad)
            y1 = min(im.height, bbox[3] + pad)
            im = im.crop((x0, y0, x1, y1))
        out_png.parent.mkdir(parents=True, exist_ok=True)
        im.save(out_png, optimize=True)
        print(f"Generated {out_png.relative_to(ROOT)} ({im.width}x{im.height}, {out_png.stat().st_size // 1024} KB)")


def main() -> None:
    _render_tex_to_png(TEX_WALKTHROUGH, ASSETS / "rtxn-protocol-walkthrough.png")
    _render_tex_to_png(TEX_COPILOT, ASSETS / "rtxn-copilot-integration.png")
    _render_tex_to_png(TEX_OUTLOOK, ASSETS / "rtxn-distributed-outlook.png")


if __name__ == "__main__":
    main()
