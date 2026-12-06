Chat log: 
https://chatgpt.com/c/6973dc57-4a90-832e-9103-be33a040d25a
https://chatgpt.com/branch/6973dc57-4a90-832e-9103-be33a040d25a/19c73e1b-4573-4322-bdb1-584ea2998d6e
To run locally
func start

## Publish the Azure Functions app

From the repository root, publish with Azure Functions Core Tools. It uses
`.funcignore` to exclude the UI directory and local settings from the upload.

```bash
func azure functionapp publish video-annotator-function
```

# logs

az webapp log tail -g video-annotator-robot -n video-annotator-function

# debugging functions
video-annotator-function -> overview -> (click on function you're debugging) -> Invocations

This will show each call along with any error messages, since they are not sent back over HTTP.

