# Review publication temp-file failure

The review payload was validated and saved. Publication failed when `gh` could
not open the temporary request file, so the request did not reach GitHub.

```mermaid
flowchart LR
    subgraph runner["Review runner filesystem"]
        publisher["post_review.py"]
        temp["Temporary JSON file<br/>in runner /tmp"]
        publisher--writes request JSON-->temp
        publisher--passes file path to gh-->gh
    end

    subgraph gh_context["gh execution context"]
        gh["gh api"]
        visible{"Can gh open the file?"}
        gh --> visible
        visible--No-->error["No such file or directory"]
        visible--Yes-->request["Send review request to GitHub"]
    end

    temp-. File unavailable to gh in this run .->visible
```

The transcript shows the `gh api --input` attempt failing with
`open /tmp/tmpebnqucvz: no such file or directory`. The script keeps its
temporary file open while `gh` runs. With a native `gh` process in the same
filesystem, that path should be readable. The log does not identify the `gh`
executable or its filesystem namespace, so a separate or proxied `gh`
execution context is the likely cause, but is not proven by this transcript.
The failure occurs before GitHub receives the review request. Passing the JSON
content directly, instead of a local path, avoids relying on shared file
visibility.
