"""flpit.http: .NET's System.Net.Http.HttpClient for Python, compiled with NativeAOT.

One native library (no .NET runtime install, no pythonnet), bound with ctypes. Sync calls
block the calling thread with the GIL released; async calls return flpit Tasks. flpit
CancellationTokens cancel requests at any phase.

    from flpit.http import HttpClient

    with HttpClient("https://api.example.com", timeout=10) as client:
        user = client.get_json("/users/1")
        r = client.post("/items", json={"name": "widget"})
        r.ensure_success()
"""
from ._client import Headers, HttpClient, HttpResponse
from ._errors import HttpRequestError, HttpStatusError, HttpTimeoutError, InvalidHeaderError
from ._native import ForkedProcessError

__all__ = ["ForkedProcessError", "Headers", "HttpClient", "HttpRequestError", "HttpResponse", "HttpStatusError", "HttpTimeoutError",
           "InvalidHeaderError"]
__version__ = "0.1.0"
