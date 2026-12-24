#!/usr/bin/env -S dotnet fsi
// Build a reviewed MemPalace commit offline. Only --publish with the reviewed digest writes refs.
open System
open System.Diagnostics
open System.IO
open System.IO.Compression
open System.Security.Cryptography
open System.Text
open System.Text.Json
open System.Text.RegularExpressions
open System.Threading

let usage =
    """Usage: publish-mempalace.fsx -- --repo PATH --commit FULL_SHA --out DIR
                                [--copilot-session UUID] [--publish --sha256 EXPECTED]
Default: read current GitHub metadata, build offline and print JSON. DIR must be outside PATH.
Use the same optional Copilot session in both runs to reproduce the attributed orphan.
Publish: rebuild, verify the SHA-256 from the dry run and atomically push to et1975/mempalace."""

type Options =
    { Repo: string
      Commit: string
      Out: string
      PublishHash: string option
      CopilotSession: Guid option }

type Wheel = { Path: string; Sha256: string }
type Release = { source: string; artifact: string; filename: string; sha256: string }

let hex label length (value: string) =
    if value.Length <> length || not (Seq.forall Uri.IsHexDigit value) then
        invalidOp $"Expected {length} hex digits for {label}"
    value.ToLowerInvariant()

let parse (argv: string list) =
    let rec collect publish fields = function
        | "--publish" :: rest when not publish -> collect true fields rest
        | (("--repo" | "--commit" | "--out" | "--sha256" | "--copilot-session") as key)
          :: (value: string) :: rest
            when not (Map.containsKey key fields || value.StartsWith("--")
                      || String.IsNullOrWhiteSpace value) ->
            collect publish (Map.add key value fields) rest
        | [] ->
            let get key = Map.tryFind key fields |> Option.defaultWith (fun () -> invalidOp usage)
            let digest = Map.tryFind "--sha256" fields |> Option.map (hex "--sha256" 64)
            if publish <> digest.IsSome then
                invalidOp "--publish and --sha256 must be supplied together"
            { Repo = Path.GetFullPath(get "--repo")
              Commit = get "--commit" |> hex "--commit" 40
              Out = Path.GetFullPath(get "--out")
              PublishHash = digest
              CopilotSession =
                  Map.tryFind "--copilot-session" fields
                  |> Option.map (fun value -> Guid.ParseExact(value, "D")) }
        | _ -> invalidOp usage
    match argv with
    | [ "--help" ] -> None
    | _ -> Some (collect false Map.empty argv)

// Leave stderr attached for diagnostics; stdout belongs to the final JSON only.
let capture (input: string) (start: ProcessStartInfo) =
    let timeout = 120_000
    let output = StringBuilder()
    use drained = new ManualResetEvent(false)
    use child = Process.Start start
    let clock = Stopwatch.StartNew()
    child.OutputDataReceived.Add(fun line ->
        if isNull line.Data then drained.Set() |> ignore
        else output.Append(line.Data).Append('\n') |> ignore)
    child.BeginOutputReadLine()
    child.StandardInput.Write input
    child.StandardInput.Close()
    // A descendant can keep the pipe open after its parent exits. Share one deadline.
    let remaining () = max 0 (timeout - int clock.ElapsedMilliseconds)
    if not (child.WaitForExit(remaining ()) && drained.WaitOne(remaining ())) then
        child.CancelOutputRead()
        if not child.HasExited then child.Kill(entireProcessTree = true)
        raise (TimeoutException $"{start.FileName} timed out after {timeout} ms")
    if child.ExitCode <> 0 then
        let command = String.concat " " start.ArgumentList
        invalidOp $"{start.FileName} {command} failed (exit {child.ExitCode})"
    output.ToString().TrimEnd('\n')

let invoke cwd program args (input: string) =
    let start = ProcessStartInfo(program, WorkingDirectory = cwd, UseShellExecute = false,
                                 RedirectStandardInput = true, RedirectStandardOutput = true)
    for arg in args do start.ArgumentList.Add arg
    for key in [ "GIT_DIR"; "GIT_WORK_TREE"; "GIT_INDEX_FILE"; "GIT_COMMON_DIR"
                 "GIT_OBJECT_DIRECTORY"; "GIT_ALTERNATE_OBJECT_DIRECTORIES" ] do
        start.Environment.Remove key |> ignore
    start.Environment["GIT_OPTIONAL_LOCKS"] <- "0"
    start.Environment["GIT_NO_REPLACE_OBJECTS"] <- "1"
    start.Environment["GIT_NO_LAZY_FETCH"] <- "1"
    start.Environment["GH_NO_UPDATE_NOTIFIER"] <- "1"
    start |> capture input

let git cwd args = invoke cwd "git" args ""

let checkSource options =
    let read = git options.Repo
    if read [ "rev-parse"; "--show-prefix" ] <> "" then invalidOp "--repo must be the worktree root"
    if read [ "rev-parse"; "HEAD" ] <> options.Commit then invalidOp "HEAD does not match --commit"
    let status =
        read [ "status"; "--porcelain"; "--untracked-files=all"; "--ignore-submodules=none" ]
    if status <> "" then invalidOp "Source worktree is dirty"
    let root = read [ "rev-parse"; "--show-toplevel" ]
    let rec checkOutside (dir: DirectoryInfo) =
        if not (isNull dir) then
            if not (isNull dir.LinkTarget) then invalidOp "Symlinks are not allowed in --out"
            if Path.TrimEndingDirectorySeparator(dir.FullName) = root then
                invalidOp "--out must be outside --repo"
            checkOutside dir.Parent
    checkOutside (DirectoryInfo options.Out)

let checkUpstream options =
    let requireAncestor endpoint query =
        let path = $"repos/MemPalace/mempalace/{endpoint}"
        let sha =
            invoke options.Repo "gh" [ "api"; "--hostname"; "github.com"; path; "--jq"; query ] ""
            |> hex endpoint 40
        git options.Repo [ "merge-base"; "--is-ancestor"; sha; options.Commit ] |> ignore
    requireAncestor "branches/develop" ".commit.sha"
    // GitHub also reports a test merge SHA for open PRs. Never accept that as a merged PR.
    let revision = """if .state == "open" and .merged == false then .head.sha
                      elif .state == "closed" and .merged == true then .merge_commit_sha
                      else error("PR closed unmerged or ambiguous") end"""
    for number in [ 1950; 1951 ] do requireAncestor $"pulls/{number}" revision

let build scratch options =
    // Exclude ignored files and keep the build backend away from the checkout.
    let archive = Path.Combine(scratch, "source.zip")
    let source = Path.Combine(scratch, "source")
    let dist = Path.Combine(scratch, "dist")
    git options.Repo [ "archive"; "--format=zip"; "--output"; archive; options.Commit ] |> ignore
    ZipFile.ExtractToDirectory(archive, source)
    invoke source "uv" [ "build"; "--offline"; "--wheel"; "--out-dir"; dist ] "" |> ignore
    let wheelName = @"\Amempalace-[A-Za-z0-9_.+-]+\.whl\z"
    match Directory.GetFiles(dist, "*.whl") with
    | [| path |] when Regex.IsMatch(Path.GetFileName path, wheelName) -> path
    | _ -> invalidOp "Expected exactly one MemPalace wheel"

let digest path =
    use stream = File.OpenRead path
    SHA256.HashData stream |> Convert.ToHexString |> _.ToLowerInvariant()

let inspect path =
    use wheel = ZipFile.OpenRead path
    let requireDefinition file name =
        match wheel.Entries |> Seq.filter (fun entry -> entry.FullName = file) |> Seq.toList with
        | [ entry ] ->
            use reader = new StreamReader(entry.Open())
            if not (Regex.IsMatch(reader.ReadToEnd(), $@"(?m)^def[ \t]+{name}[ \t]*\(")) then
                invalidOp $"Missing {name} in {file}"
        | _ -> invalidOp $"Missing or ambiguous wheel entry: {file}"
    requireDefinition "mempalace/dynamics.py" "drawer_salience"
    requireDefinition "mempalace/mcp_server/tools_read.py" "tool_find_duplicates"
    { Path = path; Sha256 = digest path }

let storeGit scratch args input =
    invoke scratch "git" ("--git-dir=store" :: args) input

// Fixed identity, timestamp and no parent: retries yield the same orphan, never a fast-forward.
let commitBody tree options =
    let identity = "MemPalace wheel <wheel@localhost> 946684800 +0000"
    let trailers =
        match options.CopilotSession with
        | None -> ""
        | Some session ->
            "\nCo-authored-by: Copilot <223556219+Copilot@users.noreply.github.com>\n"
            + $"Copilot-Session: {session:D}\n"
    $"tree {tree}\nauthor {identity}\ncommitter {identity}\n\n"
    + $"MemPalace wheel {options.Commit}\n{trailers}"

let prepare scratch options wheel =
    match options.PublishHash with
    | Some expected when expected <> wheel.Sha256 ->
        invalidOp "Wheel SHA-256 does not match --sha256"
    | _ -> ()
    // Only the temporary bare repository receives objects. It can read the source history for push.
    let store = Path.Combine(scratch, "store")
    git scratch [ "init"; "--quiet"; "--bare"; "--object-format=sha1"; "--template="; store ]
    |> ignore
    let objects =
        git options.Repo [ "rev-parse"; "--path-format=absolute"; "--git-path"; "objects" ]
    File.WriteAllText(Path.Combine(store, "objects/info/alternates"), objects + "\n")
    let filename = Path.GetFileName wheel.Path
    let blob = storeGit scratch [ "hash-object"; "-w"; "--no-filters"; wheel.Path ] ""
    let tree = storeGit scratch [ "mktree" ] $"100644 blob {blob}\t{filename}\n"
    let body = options |> commitBody tree
    let args =
        [ "hash-object"; "-t"; "commit"
          if options.PublishHash.IsSome then "-w"
          "--stdin" ]
    let artifact = storeGit scratch args body |> hex "artifact" 40
    { source = options.Commit; artifact = artifact; filename = filename; sha256 = wheel.Sha256 }

let missingRefs expected (listing: string) =
    let check pending (line: string) =
        match line.Split('\t') with
        | [| value; name |] when Map.tryFind name pending = Some value -> Map.remove name pending
        | _ -> invalidOp $"Conflicting, unexpected or duplicate remote ref: {line}"
    listing.Split('\n', StringSplitOptions.RemoveEmptyEntries) |> Array.fold check expected

let publish scratch release =
    let fork = "https://github.com/et1975/mempalace.git"
    let remote args = storeGit scratch ("-c" :: $"http.{fork}.followRedirects=false" :: args) ""
    // Use the same scratch-local remote for URL resolution, inspection and push.
    remote [ "config"; "--local"; "remote.target.url"; fork ] |> ignore
    let keys = remote [ "config"; "--name-only"; "--get-regexp"; @"^remote\.target\." ]
    if keys <> "remote.target.url" then invalidOp "Unexpected configuration for remote target"
    if remote [ "remote"; "get-url"; "--all"; "target" ] <> fork
       || remote [ "remote"; "get-url"; "--push"; "--all"; "target" ] <> fork then
        invalidOp "Refusing a rewritten remote URL"
    let tag = $"refs/tags/dreaming-{release.source}"
    let branch = $"refs/heads/dreaming/wheels/{release.source}"
    let expected = Map [ tag, release.source; branch, release.artifact ]
    let missing () =
        remote [ "ls-remote"; "--refs"; "target"; tag; branch ] |> missingRefs expected
    if not (Map.isEmpty (missing ())) then
        // No force: a racing conflicting tag or different orphan rejects the whole update.
        remote [ "push"; "--atomic"; "--no-follow-tags"; "--recurse-submodules=no"; "target"
                 $"{release.source}:{tag}"; $"{release.artifact}:{branch}" ] |> ignore
        if not (Map.isEmpty (missing ())) then invalidOp "Incomplete remote publication"

let run options =
    checkSource options
    checkUpstream options
    let scratch = Path.Combine(options.Out, Path.GetRandomFileName())
    Directory.CreateDirectory scratch |> ignore
    try
        let wheel = options |> build scratch |> inspect
        let release = wheel |> prepare scratch options
        checkSource options
        let output = Path.Combine(options.Out, release.filename)
        if not (File.Exists output) then File.Copy(wheel.Path, output)
        if digest output <> release.sha256 then invalidOp $"Conflicting output: {output}"
        if options.PublishHash.IsSome then
            checkUpstream options
            publish scratch release
        printfn "%s" (JsonSerializer.Serialize release)
    finally
        Directory.Delete(scratch, true)

let args =
    match fsi.CommandLineArgs |> Array.skip 1 |> Array.toList with
    | "--" :: tail -> tail
    | rest -> rest

match parse args with
| None -> printfn "%s" usage
| Some options -> run options
