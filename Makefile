# RISC-V Spectre Defense project: experiment and build harness
#
#   make help              list targets
#   make gem5              build gem5 (incremental)
#   make benchmarks        cross-compile PoCs + SPEC CPU2017 (if present)
#   make spec-checkpoints  SPEC: setup -> count/BBV -> SimPoints -> checkpoints
#   make poc               security check: all defenses vs. the Spectre PoCs
#   make pilot             SPEC smoke grid: heaviest region x every defense
#   make grid              performance: the six main defenses x CORES on SPEC
#   make reindex           rebuild results/results.json from run directories
#   make plot              figures from results/results.json
#
# Common overrides:
#   JOBS=4                 parallelism (scons -j and parallel gem5 runs)
#   CORES="boom p870"      which core models to sweep
#   DOCKER=0               run commands directly instead of in the container
#   PREFETCH=stride        perf with a prefetcher preset (none, nextline, stride,
#                          stride-bop); results go under <core>+<preset>

SHELL := /bin/bash
REPO  := $(patsubst %/,%,$(dir $(abspath $(lastword $(MAKEFILE_LIST)))))

# Parallel gem5 runs are bounded by memory, not CPUs. Measured peak RSS per
# SPEC run (pilot, 2026-12-04): ~1.3 GiB for the 1 GiB images (mcf, deepsjeng,
# xz), ~0.7 GiB for the rest. Pick JOBS ~ (Docker memory - 1.5 GiB) / 1.3:
# 6 for a ~9.7 GB Docker Desktop VM, 8-10 for a ~14.5 GiB one.
JOBS  ?= 6
CORES ?= boom p870
SIZE  ?= test
METHOD  ?= simpoint
MAXK    ?= 15
REGIONS ?= 4
WARMUP  ?= 20000000
MEASURE ?= 100000000
PREFETCH ?=

DOCKER_IMAGE ?= riscv-spectre-dev
# Auto-detect: inside the container the repo is bind-mounted at /work/repo.
ifeq ($(wildcard /work/repo/Makefile),)
DOCKER ?= 1
else
DOCKER ?= 0
endif

ifeq ($(DOCKER),1)
# The image id is recorded in every run's run.json (provenance across hosts).
IMAGE_ID := $(shell docker image inspect -f '{{.Id}}' $(DOCKER_IMAGE) 2>/dev/null)
RUN := docker run --rm -t -e IMAGE_ID=$(IMAGE_ID) -e HOST_NAME=$(shell hostname) -v "$(REPO)":/work/repo -w /work/repo $(DOCKER_IMAGE) bash -lc
GEM5_BIN := /work/repo/gem5/build/RISCV/gem5.opt
else
RUN := bash -lc
GEM5_BIN := $(REPO)/gem5/build/RISCV/gem5.opt
endif

# gem5 binary used by the run scripts (override to use a different build).
GEM5 ?= $(GEM5_BIN)
export GEM5

.DEFAULT_GOAL := help

# ---------------------------------------------------------------- help ----
.PHONY: help
help:
	@echo "Targets:"
	@sed -n 's/^\([a-z0-9-]*\):.*## \(.*\)/  \1|\2/p' $(MAKEFILE_LIST) \
	  | column -t -s'|'
	@echo
	@echo "DOCKER=$(DOCKER)  JOBS=$(JOBS)  CORES=$(CORES)"
	@echo "GEM5=$(GEM5)"

# --------------------------------------------------------------- build ----
.PHONY: gem5
gem5: ## Build gem5 (incremental; re-run after editing gem5/src)
	$(RUN) 'JOBS=$(JOBS) docker/build-gem5.sh'

.PHONY: gem5-clean
gem5-clean: ## Delete the gem5 build tree
	rm -rf $(REPO)/gem5/build

.PHONY: benchmarks
benchmarks: poc-bins spec-build ## Cross-compile the PoCs and SPEC CPU2017

.PHONY: spec-build
spec-build: ## Cross-compile SPEC CPU2017 from each benchmark's Spec/object.pm
	$(RUN) 'python3 scripts/spec.py build --jobs $(JOBS)'

.PHONY: spec-setup
spec-setup: ## Create SPEC run dirs and invocations for SIZE (test, train, refrate)
	$(RUN) 'python3 scripts/spec.py setup --size $(SIZE)'

.PHONY: spec-count
spec-count: spec-setup ## Atomic run to completion: instruction counts + SimPoint BBVs
	$(RUN) 'python3 scripts/spec.py count --size $(SIZE) --jobs $(JOBS)'

SIMPOINT_SRC := $(wildcard $(REPO)/simpoint/analysiscode/*.cpp $(REPO)/simpoint/analysiscode/*.h)

$(REPO)/work/simpoint/simpoint: $(SIMPOINT_SRC)
	$(RUN) 'mkdir -p work/simpoint && g++ -std=gnu++98 -O3 \
	        -include climits -include cstring -include cstdlib -include iostream \
	        -o work/simpoint/simpoint simpoint/analysiscode/*.cpp'

.PHONY: simpoint
simpoint: $(REPO)/work/simpoint/simpoint ## Build SimPoint 3.2 from simpoint/

.PHONY: spec-simpoints
spec-simpoints: simpoint ## Cluster BBVs into at most MAXK SimPoints per benchmark
	$(RUN) 'python3 scripts/spec.py simpoint --size $(SIZE) --measure $(MEASURE) --max-k $(MAXK)'

.PHONY: spec-checkpoints
spec-checkpoints: simpoint ## Checkpoint each region (METHOD simpoint or systematic)
	$(RUN) 'python3 scripts/spec.py checkpoint --size $(SIZE) --jobs $(JOBS) \
	        --method $(METHOD) --max-k $(MAXK) --regions $(REGIONS) \
	        --warmup $(WARMUP) --measure $(MEASURE)'

.PHONY: spec-status
spec-status: ## Count/checkpoint state of every SPEC invocation
	$(RUN) 'python3 scripts/spec.py status --size $(SIZE)'

.PHONY: poc-bins
poc-bins: ## Cross-compile only the Spectre PoCs (fast)
	$(RUN) 'benchmarks/build_benchmarks.sh'

# --------------------------------------------------------- experiments ----
# Security: does each defense stop the leak? Runs the single-core v1 PoCs and
# the 2-core cross-core PoC under every defense.
.PHONY: poc
poc: ## Security matrix: every defense vs. the Spectre PoCs
	$(RUN) 'python3 scripts/run_experiment.py --suite poc \
	        --cores $(CORES) --jobs $(JOBS)'

# Performance: SPEC CPU2017, the six MAIN_DEFENSES, every region. Resumable:
# re-running skips regions that already finished with the same simulator
# fingerprint. Split hosts by core (CORES=boom here, CORES=p870 there), rsync
# results/<core>/ into one tree and `make reindex`.
.PHONY: grid perf
grid: ## SPEC grid: MAIN_DEFENSES x CORES x every region (resumable)
	$(RUN) 'python3 scripts/run_experiment.py --suite spec --size $(SIZE) \
	        --cores $(CORES) --jobs $(JOBS) $(if $(DEFENSES),--defenses $(DEFENSES)) \
	        $(if $(PREFETCH),--prefetch $(PREFETCH)) $(EXTRA)'
perf: grid

# ---- Causal checks (RQ3 window, TSO, warmup). Resumable like `grid`.
.PHONY: window-sweep rob-sweep
window-sweep: ## P870 with window structures scaled (1/4, 1/2, LSQ/regs unbounded) x 4 defenses
	$(RUN) 'python3 scripts/run_experiment.py --suite spec --size $(SIZE) \
	        --cores p870_w25 p870_w50 p870_full \
	        --defenses baseline fence spt_l1 dom --jobs $(JOBS) $(EXTRA)'
	@# The stock cores: baseline only, for occupancy. Their defense runs are the
	@# main grid's (same simulation, results/fingerprint_equivalence.json).
	$(RUN) 'python3 scripts/run_experiment.py --suite spec --size $(SIZE) \
	        --cores boom_w100 p870_w100 --defenses baseline --jobs $(JOBS) $(EXTRA)'

.PHONY: tso
rob-sweep: ## P870 with unbounded LSQ/IQ/regs, ROB 128/256/512 (1120 = p870_full) x 4 defenses
	$(RUN) 'python3 scripts/run_experiment.py --suite spec --size $(SIZE) --cores robsweep \
	        --defenses baseline fence spt_l1 dom --jobs $(JOBS) $(EXTRA)'

tso: ## DoM, DoM+LVP, DoM+oracle VP with the x86-TSO M-shadow, on CORES
	$(RUN) 'python3 scripts/run_experiment.py --suite spec --size $(SIZE) --cores $(CORES) \
	        --defenses tso --jobs $(JOBS) $(EXTRA)'

# The RVWMO half is the main grid (baseline, dom, dom_lvp, dom_vp100 on CORES).
.PHONY: tso-real
tso-real: ## Real x86-TSO core (needsTSO) + M-shadow: baseline, DoM, DoM+LVP, DoM+oracle VP on CORES
	$(RUN) 'python3 scripts/run_experiment.py --suite spec --size $(SIZE) \
	        --cores $(addsuffix _tso,$(CORES)) --defenses baseline tso --jobs $(JOBS) $(EXTRA)'

.PHONY: warmup-ckpts warmup-check
warmup-ckpts: ## Re-checkpoint the pilot regions with 50M warmup into work/spec/test_w50
	$(RUN) 'python3 scripts/spec.py rewarm --size test --into test_w50 --warmup 50000000 --jobs $(JOBS)'
warmup-check: ## Pilot regions at 50M warmup x grid defenses x CORES (compare with SIZE=test)
	$(RUN) 'python3 scripts/run_experiment.py --suite spec --size test_w50 --cores $(CORES) \
	        --defenses baseline fence spt_l1 dom --jobs $(JOBS) $(EXTRA)'

.PHONY: pilot
pilot: ## SPEC pilot: heaviest region per benchmark x every defense x CORES
	$(RUN) 'python3 scripts/run_experiment.py --suite spec --size $(SIZE) --pilot \
	        --defenses all --cores $(CORES) --jobs $(JOBS)'

.PHONY: reindex
reindex: ## Rebuild results/results.json from results/<core>/... run directories
	$(RUN) 'python3 scripts/run_experiment.py --reindex --size $(SIZE)'

.PHONY: sweep
sweep: ## Speculation-window sweep (pad N nops; baseline only)
	$(RUN) 'python3 scripts/run_experiment.py --suite sweep \
	        --cores $(CORES) --jobs $(JOBS)'

.PHONY: experiment
experiment: poc grid ## Both matrices (security + performance)

.PHONY: plot
plot: ## Regenerate figures from results/results.json
	$(RUN) 'python3 scripts/plot_results.py'

.PHONY: plot-tso-real
plot-tso-real: ## Only the RVWMO vs real-TSO figure and table (fig6_tso_real_*, tables_tso_real.md)
	$(RUN) 'python3 scripts/plot_results.py --only tso-real'

# Quick smoke test: one PoC run per defense on BOOM, nothing recorded.
.PHONY: smoke
smoke: ## Fast sanity check of the three defenses on one core
	$(RUN) 'python3 scripts/run_experiment.py --suite poc --cores boom \
	        --jobs $(JOBS) --only spectre_rand --dry-summary'

# ----------------------------------------------------------------- aws ----
AWS_HOST ?=
AWS_KEY  ?=
AWS_DIR  ?= riscv-spectre-defense
AWS_SSH   = $(if $(AWS_KEY),-i $(AWS_KEY)) -o StrictHostKeyChecking=accept-new
AWS_TAR   = work/aws/riscv-spectre-$(SIZE).tar.gz

.PHONY: aws-bundle
aws-bundle: ## Pack code, binaries and SIZE checkpoints for an EC2 run (docs/AWS.md)
	SIZE=$(SIZE) scripts/aws/bundle.sh

.PHONY: aws-upload
aws-upload: ## Copy the bundle to AWS_HOST and unpack it into ~/AWS_DIR
	@test -n "$(AWS_HOST)" || { echo "set AWS_HOST=ubuntu@<ip>"; exit 1; }
	scp $(AWS_SSH) $(AWS_TAR) $(AWS_HOST):bundle.tar.gz
	ssh $(AWS_SSH) $(AWS_HOST) 'mkdir -p $(AWS_DIR) && tar -xzf bundle.tar.gz -C $(AWS_DIR)'

.PHONY: aws-fetch
aws-fetch: ## Download results from AWS_HOST and merge them into results/
	@test -n "$(AWS_HOST)" || { echo "set AWS_HOST=ubuntu@<ip>"; exit 1; }
	mkdir -p work/aws
	scp $(AWS_SSH) $(AWS_HOST):$(AWS_DIR)/work/aws/results-$(SIZE).tar.gz work/aws/
	[ ! -f results/results.json ] || cp results/results.json results/results.local-$$(date +%Y%m%d-%H%M%S).json
	tar -xzf work/aws/results-$(SIZE).tar.gz
	@cat work/aws/summary.txt

# -------------------------------------------------------------- docker ----
.PHONY: docker-build
docker-build: ## Build the toolchain image (tagged with your UID/GID)
	docker build -t $(DOCKER_IMAGE) \
	  --build-arg UID=$(shell id -u) --build-arg GID=$(shell id -g) \
	  $(REPO)/docker

.PHONY: docker-shell
docker-shell: ## Interactive shell in the container (repo at /work/repo)
	docker run --rm -it -v "$(REPO)":/work/repo -w /work/repo $(DOCKER_IMAGE)

# --------------------------------------------------------------- clean ----
.PHONY: clean
clean: ## Remove built benchmarks and simulation output (keeps checkpoints)
	rm -rf $(REPO)/benchmarks/bin $(REPO)/m5out

.PHONY: spec-clean
spec-clean: ## Delete SPEC run dirs, counts and checkpoints (work/spec)
	rm -rf $(REPO)/work/spec
