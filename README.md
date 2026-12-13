# Modeling Hardware-based Spectre Defenses on RISC-V

## Authors: Aidan Aalund, Logan Bristol, Andres Wearden

## Description

This repository contains source code for our course project for **ECE 382N-Sec: Security at the HW/SW Interface** (taught by Dr. Neil Zhao). The project aims to review hardware defenses to Spectre vulnerabilities on high-performance RISC-V processors. Within the gem5 cycle-level simulator, two configurations for `o3cpu` are created to loosely model processors from academic and industry designs. We implement RV64 versions of x86-64 Spectre defenses such as the `lfence` instruction, [speculative privacy tracking](https://github.com/FPSG-UIUC/SPT) (SPT) (Choudhary et al.), and [Delay on Miss + Value Prediction](https://dl.acm.org/doi/10.1145/3307650.3322216) (Sakalis et al.). Benchmarks validate functionality with a Spectre v1 proof-of-concept and selected SPEC CPU2017 benchmarks. Full results can be seen in `docs/paper.pdf`.

## How to use

We reccomend using the project's Docker image (see `docker/README.md`). 
`make help` lists every target.

## Credits

The authors credit the developers of gem5, SimPoint 3.2, SPEC CPU2017, and Neil Zhao for creating software used in this project.
