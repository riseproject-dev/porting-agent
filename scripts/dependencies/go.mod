// Dependabot inventory for stable gh-aw releases. This is not a Go application.
// A gh-aw update also requires reviewed binary hashes, regenerated workflows,
// and a reviewed Result reader (`run_result`) before it can be merged.
module riseproject.dev/porting-agent/dependency-monitor

go 1.25.0

require github.com/github/gh-aw v1.4.12
