"""Linux resource limits applied before loading the optional SemIf runtime."""
import resource
import runpy


if __name__ == "__main__":
    resource.setrlimit(resource.RLIMIT_AS, (8 * 1024**3, 8 * 1024**3))
    resource.setrlimit(resource.RLIMIT_CPU, (300, 300))
    resource.setrlimit(resource.RLIMIT_FSIZE, (8 * 1024**2, 8 * 1024**2))
    runpy.run_module("semif_phase1.cli", run_name="__main__")
