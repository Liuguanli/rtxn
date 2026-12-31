#!/usr/bin/env python3
"""Render the README diagrams with pdfLaTeX, pdftoppm and Pillow.

Run `python3 scripts/generate_readme_visuals.py` from a checkout. The diagrams
are self-contained adaptations of the paper example, integration and outlook.
"""

from __future__ import annotations

import os
import shutil
import subprocess
import tempfile
from pathlib import Path

from PIL import Image, ImageChops

ROOT = Path(__file__).resolve().parents[1]
ASSETS = ROOT / "docs" / "assets"

PREAMBLE = r"""\documentclass{article}
\usepackage[paperwidth=22cm,paperheight=10cm,margin=0.5cm]{geometry}
\pagestyle{empty}
\usepackage[T1]{fontenc}
\usepackage{libertine}
\usepackage[varqu]{zi4}
\usepackage{newtxmath}
\usepackage{tikz}
\usetikzlibrary{arrows.meta}
\definecolor{ink}{HTML}{112F48}
\definecolor{muted}{HTML}{485F70}
\definecolor{rule}{HTML}{CDDCE5}
\definecolor{blue}{HTML}{165A8E}
\definecolor{green}{HTML}{0E7F64}
\definecolor{amber}{HTML}{96500B}
\definecolor{orange}{HTML}{D97706}
\definecolor{purple}{HTML}{92477F}
\tikzset{
  title/.style={font=\sffamily\bfseries\fontsize{11}{13}\selectfont},
  detail/.style={font=\sffamily\fontsize{9}{11}\selectfont,text=muted},
  file/.style={font=\ttfamily\bfseries\fontsize{11}{13}\selectfont},
  badge/.style={circle,minimum size=.82cm,text=white,font=\sffamily\large\bfseries},
  link/.style={-{Stealth[length=2.4mm,width=1.8mm]},line width=.9pt},
  panel/.style={rounded corners=5pt,draw=rule,line width=.6pt,fill=white},
}
\newcommand{\rowlabel}[5]{%
  \node[badge,fill=#2] at (.88,#1) {#3};
  \node[file,anchor=west] at (1.56,#1-.24) {#4};
  \node[detail,anchor=west] at (1.56,#1+.28) {#5};}
\newcommand{\steptext}[5]{%
  \node[title,text=#3] at (#1,#2-.25) {#4};
  \node[detail] at (#1,#2+.28) {#5};}
\begin{document}
\noindent\begin{tikzpicture}[x=1cm,y=-1cm,inner sep=0pt,text=ink,
  font=\sffamily,line cap=round,line join=round]
"""

WALKTHROUGH = r"""
\draw[panel] (0,0) rectangle (20,7.03);
\fill[blue!6,rounded corners=5pt] (.02,.02) rectangle (19.98,2.08);
\draw[rule] (0,2.08) -- (20,2.08) (0,4.03) -- (20,4.03);
\rowlabel{1.04}{blue}{A}{results.csv}{B-tree: 273\,$\mu$s/query}
\rowlabel{3.05}{amber}{C}{conclusion.tex}{Published view N}
\rowlabel{5.01}{green}{B}{abstract.tex}{Active task B1}

\foreach \x/\v/\latency/\speed in {7.55/0/210/1.3,12.38/1/130/2.1,17.31/2/78/3.5}{
  \node[detail,text=blue] at (\x,.57) {$r_{\v}$\quad \latency\,$\mu$s/query};
  \node[text=blue,font=\sffamily\bfseries\boldmath\fontsize{17}{19}\selectfont]
    at (\x,1.36) {$\speed\times$};
}
\draw[link,blue] (8.77,1.36) -- (11.16,1.36);
\draw[link,blue] (13.6,1.36) -- (16.09,1.36);

\steptext{7.55}{3.05}{ink}{Publish $1.3\times$}{Pin $r_0$ at commit}
\steptext{12.38}{3.05}{amber}{Flag for review}{C has already exited}
\steptext{17.31}{3.05}{amber}{Still flagged}{Text still says $1.3\times$}
\draw[link,orange,densely dashed] (9.28,3.05) -- (10.43,3.05);
\draw[link,orange,densely dashed] (14.35,3.05) -- (15.53,3.05);
\node[detail] at (7.55,5.01) {Not yet active};
\steptext{12.38}{5.01}{ink}{Draft $2.1\times$}{B reads $r_1$}
\steptext{17.31}{5.01}{green}{Publish $3.5\times$}{B revises after the alert}
\draw[link,green] (13.82,5.01) -- (15.47,5.01);
\draw[link,blue] (7.55,1.88) -- (7.55,2.38);
\foreach \x in {12.38,17.31} \draw[link,orange] (\x,1.88) -- (\x,2.38);

\fill[ink,rounded corners=5pt] (0,5.98) rectangle (20,7.03);
\node[anchor=west,text=white] at (.49,6.51) {\texttt{read\_set} at the $r_2$ update};
\node[text=white] at (9.48,6.51) {\texttt{(N, results.csv, $r_0$)}};
\draw[white!38!ink] (12.76,6.24) -- (12.76,6.78);
\node[text=white] at (16.23,6.51) {\texttt{(B1, results.csv, $r_1$)}};
"""

COPILOT = r"""
\draw[panel,fill=blue!4] (0,0) rectangle (20,1.82);
\draw[panel,fill=green!4] (0,2.06) rectangle (20,5.29);
\foreach \y/\tone/\heading/\subtitle in {
  .91/blue/Default plugin/Alerts only,
  3.00/green/Managed setup/Private worktrees}{
  \fill[\tone,rounded corners=1.5pt] (.35,\y-.48) rectangle (.46,\y+.48);
  \node[title,anchor=west,text=\tone] at (.78,\y-.25) {\heading};
  \node[detail,anchor=west] at (.78,\y+.28) {\subtitle};
  \draw[link,\tone] (8.55,\y) -- (9.46,\y);
  \draw[link,\tone] (13.91,\y) -- (14.82,\y);
}
\steptext{6.50}{.91}{ink}{Observe tool calls}{Record file versions}
\steptext{11.68}{.91}{ink}{Recheck inputs}{At start and on prompts}
\steptext{17.27}{.91}{blue}{Warn the agent}{No Git commit gate}
\steptext{6.50}{3.00}{ink}{Hooks or MCP}{Capture dependencies}
\steptext{11.68}{3.00}{ink}{Coordinator}{Check reads and run tests}
\steptext{17.27}{3.00}{green}{Control publication}{Reject or publish}

\draw[green!30] (.4,3.88) -- (19.6,3.88);
\node[title,anchor=west,text=green] at (.78,4.56) {On approval};
\node at (6.50,4.56) {Log intent in SQL};
\draw[link,green] (8.55,4.56) -- (9.46,4.56);
\node at (11.68,4.56) {Git CAS on \texttt{main}};
\draw[link,green] (13.91,4.56) -- (14.82,4.56);
\node at (17.27,4.56) {Finalize pins and notices};
"""

OUTLOOK = r"""
\fill[ink,rounded corners=5pt] (0,0) rectangle (20,1.31);
\node[title,anchor=west,text=white] at (.52,.65) {Proposed cloud dependency service};
\node[anchor=east,text=white] at (19.48,.65)
  {\texttt{results.csv}\quad $r_2$\quad $3.5\times$};
\draw[muted,line width=.8pt] (10,1.31) -- (10,1.76) (3.22,1.76) -- (16.78,1.76);
\foreach \x/\tone/\heading/\subtitle/\action in {
  3.22/blue/Remote task B/Replica serves $r_1$ ($2.1\times$)/Check before commit,
  10/amber/Persistent view/\texttt{conclusion.tex} cites $1.3\times$/Keep $r_0$ after C exits,
  16.78/purple/Agent memory/A summary still says $1.3\times$/Recheck before reuse}{
  \draw[link,muted] (\x,1.76) -- (\x,2.20);
  \draw[panel,fill=\tone!4,draw=\tone!45] (\x-3.22,2.26) rectangle (\x+3.22,4.69);
  \node[title,text=\tone] at (\x,2.80) {\heading};
  \node[detail] at (\x,3.47) {\subtitle};
  \node[font=\sffamily\bfseries] at (\x,4.12) {\action};
}
"""


def render(body: str, output: Path) -> None:
    env = os.environ.copy()
    if Path("/Library/TeX/texbin").is_dir():
        env["PATH"] = "/Library/TeX/texbin:" + env.get("PATH", "")
    latex = shutil.which("pdflatex", path=env["PATH"])
    raster = shutil.which("pdftoppm", path=env["PATH"])
    if not latex or not raster:
        raise RuntimeError("pdflatex and pdftoppm are required to build README visuals")

    with tempfile.TemporaryDirectory(prefix="rtxn-vis-") as tmp:
        directory = Path(tmp)
        source = PREAMBLE + body + "\\end{tikzpicture}\n\\end{document}\n"
        (directory / "diagram.tex").write_text(source, encoding="utf-8")
        result = subprocess.run(
            [
                latex,
                "-no-shell-escape",
                "-interaction=nonstopmode",
                "-halt-on-error",
                "diagram.tex",
            ],
            cwd=directory,
            env=env,
            capture_output=True,
            text=True,
            check=False,
        )
        if result.returncode or "Overfull" in result.stdout:
            raise RuntimeError(f"Layout failed for {output.name}:\n{result.stdout[-1600:]}")
        subprocess.run(
            [raster, "-png", "-r", "320", "-singlefile", "diagram.pdf", "diagram"],
            cwd=directory,
            env=env,
            check=True,
            stdout=subprocess.DEVNULL,
        )
        with Image.open(directory / "diagram.png") as image:
            rgb = image.convert("RGB")
        bounds = ImageChops.difference(rgb, Image.new("RGB", rgb.size, "white")).getbbox()
        if not bounds:
            raise RuntimeError(f"Empty diagram: {output.name}")
        left, top, right, bottom = bounds
        pad = 22
        if min(left, top, rgb.width - right, rgb.height - bottom) < pad:
            raise RuntimeError(f"Diagram exceeds page margins: {output.name}")
        rgb.crop((left - pad, top - pad, right + pad, bottom + pad)).save(output, optimize=True)
        print(f"Generated {output.relative_to(ROOT)}")


def main() -> None:
    ASSETS.mkdir(parents=True, exist_ok=True)
    render(WALKTHROUGH, ASSETS / "rtxn-protocol-walkthrough.png")
    render(COPILOT, ASSETS / "rtxn-copilot-integration.png")
    render(OUTLOOK, ASSETS / "rtxn-distributed-outlook.png")


if __name__ == "__main__":
    main()
