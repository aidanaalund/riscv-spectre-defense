# Docker dev environment

A **thin layer on the official `ghcr.io/gem5/ubuntu-24.04_all-dependencies` image**
(GCC 13.3 + gem5's full build stack), adding only the `riscv64-linux-gnu` cross compiler
(+ its target libc) and matplotlib/numpy.

## Image contents

The image has only the **toolchain + dependencies** (the official gem5 build
deps, plus the `riscv64-linux-gnu` cross compiler and the Python plotting stack
this layer adds). It does **not** contain a built gem5 — gem5 is vendored in this repo
(`./gem5`, v25.1.0.1 plus the project's changes) and builds into `./gem5/build`
(git-ignored).
