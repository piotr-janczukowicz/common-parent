[![Codacy Badge](https://app.codacy.com/project/badge/Grade/66957501585041d8a742c01c3d00591b)](https://app.codacy.com/gh/piotr-janczukowicz/common-parent/dashboard?utm_source=gh&utm_medium=referral&utm_content=&utm_campaign=Badge_grade)
[![Build](https://github.com/piotr-janczukowicz/common-parent/actions/workflows/main.yml/badge.svg)](https://github.com/piotr-janczukowicz/common-parent/actions/workflows/main.yml)
[![Maven Central](https://img.shields.io/maven-central/v/io.github.piotr-janczukowicz/common-parent)](https://central.sonatype.com/artifact/io.github.piotr-janczukowicz/common-parent)
[![License: MIT](https://img.shields.io/badge/license-MIT-blue.svg)](LICENSE)
![Java 21](https://img.shields.io/badge/Java-21-orange.svg)

# common-parent

The Maven parent POM of the `io.github.piotr-janczukowicz` libraries. It pins the dependency and plugin versions, runs the
quality checks on every module that has Java sources, and holds the profiles and the reusable GitHub Actions workflows that
release a library to Maven Central. Set it as the parent of a project and the same build, checks and release steps apply.

**Requirements:** Java 21 and Maven 3.9 or newer (the build fails on other versions). It is published on
[Maven Central](https://central.sonatype.com/artifact/io.github.piotr-janczukowicz/common-parent) as a `pom`:

```xml
<parent>
    <groupId>io.github.piotr-janczukowicz</groupId>
    <artifactId>common-parent</artifactId>
    <version>LATEST_VERSION</version>
    <relativePath/>
</parent>
```

Replace `LATEST_VERSION` with the version in the Maven Central badge at the top of this page, or with the newest entry on
the [releases page](https://github.com/piotr-janczukowicz/common-parent/releases).

Versions are whole numbers (`15`); a library that has its own release line keeps the number as the last part, like
`2026.3.10.0`.

## What a project gets

| | |
|---|---|
| **Compiler** | Java 21 (`maven.compiler.release`), `-parameters`, and [NullAway](https://github.com/uber/NullAway) on main code |
| **Generated sources** | `src/generated/java`, when a module has it, compiles into the jar with `src/main/java`. A code generator writes it (such as the record builders of the generated API modules); Checkstyle, PMD, Spotless and NullAway leave it alone, and JaCoCo skips the types it marks with common-core's `@Generated` |
| **Dependency versions** | Managed for Jackson 3 and JUnit 6 (both by BOM), SLF4J, JSpecify, OkHttp, AssertJ, Mockito, WireMock, ArchUnit, ByteBuddy, LogCaptor and json-schema-validator. List only the artifact, never the version |
| **Default dependencies** | `jspecify` (compile) and JUnit Jupiter, AssertJ, Mockito and Mockito's JUnit extension (test) in every module |
| **Plugin versions** | Pinned for every plugin the build uses, and kept up to date by Dependabot |
| **Checks** | Spotless, tidy, the enforcer, Checkstyle, PMD and JaCoCo, described below |
| **License files** | `LICENSE` and, when there is one, `THIRD-PARTY-NOTICES.md` of the repository root go into `META-INF` of every module's jar. Run Maven from the repository root |
| **Profiles** | `java-sources`, `release`, `central` and the opt-in `pmd-test` |

## Quality checks

Every check fails the build, so a module that passes `mvn verify` is formatted and covered the same way as every other one.

- **Spotless** (`validate`): Palantir Java Format, formatted Javadoc and annotations, no trailing whitespace, a final newline.
  Run `mvn spotless:apply` to fix a violation.
- **NullAway** (`compile`) checks the main code of every `@NullMarked` package in JSpecify mode, generics included. It runs
  as the only check of the [Error Prone](https://errorprone.info) compiler plugin, in a forked javac, so it needs a JDK of
  21.0.8 or newer. Test code and generated sources are not checked; callers see a type marked with common-core's `@Generated` as unannotated.
  Run with `-Dnullaway.severity=WARN` to list every finding without failing the build. In IntelliJ, either add the
  compiler's `-J--add-exports` flags to the shared build process VM options or let Maven run NullAway.
- **tidy** checks that `pom.xml` is formatted. **Enforcer** (`verify`) requires Java `[21,22)` and Maven `3.9.0` or newer,
  forbids `<repositories>` in a project POM (use `settings.xml` or a mirror) and duplicate dependency versions.
- **Checkstyle** with the configuration of [`common-build-config`](common-build-config), on modules with Java sources.
- **PMD** with the ruleset in the module's own `pmd/pmd-ruleset.xml`, which each project owns. A module of API model types
  can start from the shared `pmd-model-ruleset.xml` of `common-build-config` and exclude only what it must:

  ```xml
  <rule ref="pmd-model-ruleset.xml">
    <exclude name="CyclomaticComplexity"/>
  </rule>
  ```

  Add `-Ppmd-test` to run every PMD rule on the test sources too, with the rules from `common-build-config`.
- **Parallel tests** are opt-in. Set `<junit.parallel.enabled>true</junit.parallel.enabled>` in a module whose test classes
  share no state: surefire and failsafe then run the classes on `junit.parallel.threads` threads (4 by default) and the methods
  of one class on one thread. Annotate a timing-sensitive class with `@Isolated`.
- **JaCoCo** merges the unit-test and integration-test coverage and enforces these minimums, on the whole module and on every
  class:

  | Counter | Module | Class |
  |---|---|---|
  | Instruction | 98 % | 95 % |
  | Branch | 85 % | 85 % |
  | Line | 98 % | 98 % |
  | Complexity | 90 % | 90 % |
  | Method | 100 % | 100 % |
  | Class | 100 % | |

Checkstyle, PMD and JaCoCo belong to the `java-sources` profile, which is active when the module has a `src/main/java`
folder, so a module with only a POM, like this one, skips them.

## Profiles

| Profile | When | What it does |
|---|---|---|
| `java-sources` | automatic, when `src/main/java` exists | Checkstyle, PMD and the JaCoCo gate |
| `release` | the release workflows | Skips the tests and the checks: the code on `main` has already passed them in its pull request |
| `central` | the mirror workflow | Attaches sources and Javadoc and signs the artifacts for Maven Central. A project with `src/javadoc-placeholder/README.md` publishes that directory as its Javadoc jar instead |
| `pmd-test` | `-Ppmd-test`, opt in | Runs all PMD rules on the test sources and fails on a violation |

## Reusable workflows

The release steps live here, so every repository releases the same way. A repository calls them from its own workflows and
pins the commit of a `vN` tag:

```yaml
jobs:
  release:
    permissions:
      contents: write
      packages: write
    if: github.ref == format('refs/heads/{0}', github.event.repository.default_branch)
    uses: piotr-janczukowicz/common-parent/.github/workflows/reusable-release-package.yml@<commit sha of a vN tag> # vN
    secrets: inherit
```

| Workflow | What it does |
|---|---|
| `reusable-release-package.yml` | Works out the next version, deploys it to GitHub Packages, tags it and creates the GitHub release. In a private repository it then deletes old package versions, keeping the newest 3 (`keep-versions`; `packages` lists the packages when there are several) |
| `reusable-next-snapshot.yml` | Opens the pull request that moves the POMs to the next `-SNAPSHOT` after a release |
| `reusable-python-checks.yml` | Runs a repository's Python checks (`bash scripts/ci_checks.sh` by default) on Python 3.14 |

`common-parent` itself keeps its own `release.yml`: it also sets the `common-build-config.version` property and releases
every module.

## Mirroring releases to Maven Central

`central-mirror.yml` ("Mirror releases to Maven Central") is started by hand. It takes the newest `v<version>` tag of every
repository listed in [`.github/central-mirror.json`](.github/central-mirror.json) and checks whether Maven Central has that
version of each artifact the repository publishes. When anything is missing it builds every listed repository at its tag, in
list order, signs the artifacts, and uploads the ones Central lacks as a single Central Portal deployment. It never tags,
versions or touches GitHub Packages.

- **List:** `repos` is ordered like the dependency graph (a repository after the ones it depends on); `artifacts` names every
  artifactId a repository publishes. To add a repository, append an entry; a repository without a tag is skipped.
  An entry with a `version` mirrors that version instead of the newest one. List the repository once more with it when
  another repository still depends on an older version.
- **Dependencies:** a tag may use a version of the group only if Central has it or an earlier repository of the list builds
  it. The plan job reads the tag POMs and fails before any build otherwise. The build resolves from Maven Central only
  (`.github/central-mirror-settings.xml`), so nothing else can satisfy a dependency.
- **Bundle:** each repository is built with `mvn deploy -Pcentral -Prelease -DskipUpload=true`, which makes the Central
  plugin write its bundle without uploading it. The helper `.github/scripts/central_mirror.py` merges the bundles, keeps
  the missing components, and checks signatures, checksums, sources and javadoc jars, and release versions.
  It leaves out the SHA-256 and SHA-512 files: Central requires only MD5 and SHA-1, and its monthly limit counts every
  file.
  If the plugin cannot build bundles without uploading, split the `central` profile into a signing part (sources, javadoc,
  gpg) and the publishing part, deploy the signing part to a file repository and zip that instead.
- **Pending deployments:** after an upload the run keeps a `central-deployment` record artifact (90 days). A later run that
  would upload the same missing set skips while that deployment is not `FAILED`; publish or drop it in the Portal, or use
  `ignore_pending`. Dry runs ignore the record and never write one.

| Input | Default | Meaning |
|---|---|---|
| `dry_run` | `true` | Plan, build, sign and assemble the bundle (kept as the `central-bundle` artifact), but upload nothing |
| `publishing_type` | `variable` | `USER_MANAGED` waits for Publish in the Portal; `AUTOMATIC` publishes after validation; `variable` uses the repository variable below |
| `ignore_pending` | `false` | Upload even if an earlier run already uploaded the same missing set |

**Variable:** `CENTRAL_PUBLISHING_TYPE` (`USER_MANAGED` when unset, or `AUTOMATIC`).
**Secrets**, in the `release` environment, which the publish job uses (so it waits for the environment's approval and runs
only from the branches and tags the environment allows): `CENTRAL_USERNAME`, `CENTRAL_PASSWORD`, `GPG_PRIVATE_KEY`,
`GPG_PASSPHRASE`. `REPOS_READ_TOKEN` (a read-only token for the listed repositories) is needed only once a private
repository joins the list.

**First dry run:** run the workflow with the defaults (`dry_run` on) from a branch the `release` environment allows. Check
that the plan lists the expected missing components, that every repository builds in order, and that the log of the
`probe` step shows the Portal's answer for the `published` endpoint. Then download the `central-bundle` artifact and
inspect it: one directory per missing component, `.asc`, `.md5` and `.sha1` for every file, and no `-SNAPSHOT`. Run again
with `dry_run` off to upload, and click Publish on the deployment in the Portal.

## Modules

- **`common-build-config`** holds `checkstyle.xml` and `pmd-test-ruleset.xml`. The parent pulls them in as plugin
  dependencies, so a project does not copy them.

## Security

See [SECURITY.md](SECURITY.md) to report a vulnerability.

## License

See [LICENSE](LICENSE).
