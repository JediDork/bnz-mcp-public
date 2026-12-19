# Contributing
Use short-lived feature branches and pull requests into main. All branches, commit messages, issues, workflow logs and artifacts of a public repository should be treated as public. Keep main deployable; release by tagging a reviewed commit on main with a version such as v0.1.0. CI builds and tests each change; version tags trigger publishing. Prefer pinning deployed images to an explicit version or digest.
 
Use synthetic fixtures only. Never commit real bank information, household identifiers, credentials, access tokens, HAR captures, account nicknames, local host details, database files or logs. Do not use production credentials in CI. Review the complete staged diff, including tests, examples, filenames and commit messages. Run a secret scanner and check for personal information before pushing. Treat secret scanning as a supplement, not a replacement for review.
 
For security reports, see SECURITY.md. For ordinary bugs, provide a minimal synthetic reproduction, error code and image version without raw diagnostic output.
