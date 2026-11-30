// Test and benchmark server for flpit-http: an ASP.NET Core minimal API on Kestrel.
//
// Every endpoint reports or produces exactly what the tests check: method, path, raw query,
// headers (incl. duplicates), body (length + sha256 + base64 for small bodies), status codes,
// redirects, encodings, charsets, streaming and slow responses. Run it with
//     dotnet run -c Release -- --urls http://127.0.0.1:8765
// or as the container in this folder (Dockerfile). Kestrel uses every core it is given.
using System.Collections.Concurrent;
using System.IO.Compression;
using System.Security.Cryptography;
using System.Text;
using System.Text.Json;
using System.Text.Json.Serialization;
using Microsoft.AspNetCore.Server.Kestrel.Core;

Encoding.RegisterProvider(CodePagesEncodingProvider.Instance);

var builder = WebApplication.CreateSlimBuilder(args);
builder.Logging.ClearProviders();
builder.WebHost.ConfigureKestrel(o =>
{
    o.AddServerHeader = false;
    o.Limits.MaxRequestBodySize = null;          // uploads of any size
    o.Limits.MinRequestBodyDataRate = null;      // slow uploads are tested on purpose
    o.Limits.MinResponseDataRate = null;         // so are slow readers
    o.Limits.MaxRequestLineSize = 64 * 1024;     // long query strings
    o.Limits.MaxRequestHeadersTotalSize = 1024 * 1024;
    o.ConfigureEndpointDefaults(l => l.Protocols = HttpProtocols.Http1);
});
builder.Services.ConfigureHttpJsonOptions(o =>
    o.SerializerOptions.DefaultIgnoreCondition = JsonIgnoreCondition.WhenWritingNull);

var app = builder.Build();
string[] all = ["GET", "POST", "PUT", "PATCH", "DELETE", "HEAD", "OPTIONS"];
var echoJson = new JsonSerializerOptions();     // keeps nulls and the snake_case keys as written

async Task<byte[]> ReadBody(HttpRequest req)
{
    using var ms = new MemoryStream();
    await req.Body.CopyToAsync(ms);
    return ms.ToArray();
}

async Task Send(HttpContext ctx, int status, byte[]? body, string? contentType = null, params (string, string)[] headers)
{
    ctx.Response.StatusCode = status;
    if (contentType is not null) ctx.Response.ContentType = contentType;
    foreach (var (k, v) in headers) ctx.Response.Headers.Append(k, v);
    if (status is 204 or 304 or < 200) return;
    ctx.Response.ContentLength = body?.Length ?? 0;
    if (body is { Length: > 0 }) await ctx.Response.Body.WriteAsync(body);
}

async Task Echo(HttpContext ctx)
{
    var req = ctx.Request;
    var body = await ReadBody(req);
    var headers = new List<string[]>();
    foreach (var h in req.Headers)
        foreach (var v in h.Value) headers.Add([h.Key, v ?? ""]);
    var query = new Dictionary<string, string[]>();
    foreach (var q in req.Query) query[q.Key] = q.Value.Select(v => v ?? "").ToArray();
    var info = new Dictionary<string, object?>
    {
        ["method"] = req.Method,
        ["path"] = req.PathBase.Add(req.Path).Value,
        ["query_string"] = req.QueryString.HasValue ? req.QueryString.Value![1..] : "",
        ["query"] = query,
        ["headers"] = headers,
        ["http_version"] = req.Protocol.Replace("HTTP/", ""),
        ["body_len"] = body.Length,
        ["body_sha256"] = Convert.ToHexStringLower(SHA256.HashData(body)),
        ["body_b64"] = body.Length <= 4096 ? Convert.ToBase64String(body) : null,
    };
    await Send(ctx, 200, JsonSerializer.SerializeToUtf8Bytes(info, echoJson), "application/json", ("x-echo", "1"));
}

app.MapMethods("/echo", all, Echo);
app.MapMethods("/echo/{**rest}", all, Echo);

app.MapGet("/status/{code:int}", (HttpContext ctx, int code, string? body) =>
    Send(ctx, code, string.IsNullOrEmpty(body) ? null : Encoding.UTF8.GetBytes(body), "text/plain", ("x-status", code.ToString())));

app.MapMethods("/status-any/{code:int}", all, async (HttpContext ctx, int code) =>
{
    await ReadBody(ctx.Request);
    await Send(ctx, code, null, null, ("x-status", code.ToString()));
});

app.MapMethods("/redirect/{n:int}", all, async (HttpContext ctx, int n, int? status) =>
{
    await ReadBody(ctx.Request);
    var s = status ?? 302;
    await Send(ctx, s, null, null, ("location", n > 1 ? $"/redirect/{n - 1}?status={s}" : "/echo/final"));
});
app.MapGet("/redirect-to", (HttpContext ctx, string url, int? status) => Send(ctx, status ?? 302, null, null, ("location", url)));
app.MapGet("/redirect-loop", (HttpContext ctx) => Send(ctx, 302, null, null, ("location", "/redirect-loop")));

app.MapGet("/cookies/set", (HttpContext ctx, int? n) =>
    Send(ctx, 200, "ok"u8.ToArray(), "text/plain",
         Enumerable.Range(0, n ?? 3).Select(i => ("set-cookie", $"c{i}=v{i}; Path=/; HttpOnly")).ToArray()));

app.MapGet("/headers/dup", (HttpContext ctx) =>
    Send(ctx, 200, "ok"u8.ToArray(), "text/plain",
         ("x-multi", "a"), ("x-multi", "b"), ("x-multi", "c, d"), ("Content-Language", "de"), ("Content-Language", "en")));

app.MapGet("/headers/big", (HttpContext ctx, int? n, int? size) =>
    Send(ctx, 200, "ok"u8.ToArray(), "text/plain",
         Enumerable.Range(0, n ?? 50).Select(i => ($"x-h{i}", new string('v', size ?? 200))).ToArray()));

app.MapGet("/bytes/{n:int}", (HttpContext ctx, int n, int? seed) =>
    Send(ctx, 200, Payload.Det(n, seed ?? 0), "application/octet-stream"));

app.MapGet("/stream/{n:int}", async (HttpContext ctx, int n, int? chunk, int? seed) =>
{
    var data = Payload.Det(n, seed ?? 0);           // no Content-Length: Kestrel sends it chunked
    var step = Math.Max(1, chunk ?? 1024);
    ctx.Response.ContentType = "application/octet-stream";
    await ctx.Response.StartAsync();
    for (var i = 0; i < data.Length; i += step)
        await ctx.Response.Body.WriteAsync(data.AsMemory(i, Math.Min(step, data.Length - i)));
});

app.MapGet("/slow/headers", async (HttpContext ctx, double delay) =>
{
    try { await Task.Delay(TimeSpan.FromSeconds(delay), ctx.RequestAborted); }
    catch (OperationCanceledException) { return; }
    await Send(ctx, 200, "late"u8.ToArray(), "text/plain");
});

app.MapGet("/slow/body", async (HttpContext ctx, int? chunks, double? delay, int? size) =>
{
    var piece = Encoding.ASCII.GetBytes(new string('x', size ?? 100));
    ctx.Response.ContentType = "application/octet-stream";
    await ctx.Response.StartAsync();
    try
    {
        for (var i = 0; i < (chunks ?? 10); i++)
        {
            await ctx.Response.Body.WriteAsync(piece, ctx.RequestAborted);
            await ctx.Response.Body.FlushAsync(ctx.RequestAborted);
            await Task.Delay(TimeSpan.FromSeconds(delay ?? 0.1), ctx.RequestAborted);
        }
    }
    catch (OperationCanceledException) { }
});

app.MapGet("/encoded/{enc}", (HttpContext ctx, string enc, int? n, int? seed) =>
{
    var count = n ?? 10000;
    var raw = Encoding.ASCII.GetBytes(Convert.ToHexStringLower(Payload.Det(count, seed ?? 0))[..count]);
    byte[] data;
    switch (enc)
    {
        case "gzip": data = Payload.Compress(raw, s => new GZipStream(s, CompressionLevel.Optimal, true)); break;
        case "deflate": data = Payload.Compress(raw, s => new ZLibStream(s, CompressionLevel.Optimal, true)); break;   // HTTP "deflate" is zlib
        case "identity": data = raw; break;
        default: return Send(ctx, 400, "unknown"u8.ToArray());
    }
    return Send(ctx, 200, data, "text/plain", ("content-encoding", enc));
});

app.MapGet("/text", (HttpContext ctx, string? charset, string? s) =>
{
    var cs = charset ?? "utf-8";
    var text = s ?? "Grüße, 世界 ✓";
    byte[] data = cs.ToLowerInvariant() switch
    {
        "utf-8" => Encoding.UTF8.GetBytes(text),
        "latin-1" => Encoding.Latin1.GetBytes(text),
        "utf-16" => [.. Encoding.Unicode.GetPreamble(), .. Encoding.Unicode.GetBytes(text)],   // like Python: BOM + little-endian
        "cp1252" => Encoding.GetEncoding(1252).GetBytes(text),
        var other => Encoding.GetEncoding(other).GetBytes(text),
    };
    return Send(ctx, 200, data, $"text/plain; charset={cs}");
});

app.MapGet("/json/item/{itemId:int}", (int itemId, string? name, string[]? tags) =>
    Results.Json(new Item(itemId, name ?? "widget", [.. tags ?? []], null)));
app.MapPost("/json/item", (Item item) => Results.Json(item, statusCode: 201));
app.MapPut("/json/item/{itemId:int}", (int itemId, Item item) => Results.Json(item with { ItemId = itemId }));

app.MapPost("/form", async (HttpContext ctx) =>
{
    var form = await ctx.Request.ReadFormAsync();
    var outp = new Dictionary<string, List<string>>();
    foreach (var kv in form)
        foreach (var v in kv.Value) (outp.TryGetValue(kv.Key, out var l) ? l : outp[kv.Key] = []).Add(v ?? "");
    foreach (var f in form.Files)
        (outp.TryGetValue(f.Name, out var l) ? l : outp[f.Name] = []).Add($"<file {f.FileName} {f.Length}>");
    return Results.Json(outp);
});

app.MapPost("/upload", async (HttpContext ctx) =>
{
    var form = await ctx.Request.ReadFormAsync();
    var files = new List<object>();
    foreach (var f in form.Files.GetFiles("files"))
    {
        using var ms = new MemoryStream();
        await f.CopyToAsync(ms);
        files.Add(new { name = f.FileName, type = f.ContentType, len = f.Length, sha256 = Convert.ToHexStringLower(SHA256.HashData(ms.ToArray())) });
    }
    return Results.Json(new { note = form["note"].ToString(), files });
});

app.MapPost("/json/echo", async (HttpContext ctx) => await Send(ctx, 200, await ReadBody(ctx.Request), "application/json"));
app.MapPost("/sink", async (HttpContext ctx) =>
    await Send(ctx, 200, Encoding.ASCII.GetBytes((await ReadBody(ctx.Request)).Length.ToString()), "text/plain"));
app.MapGet("/empty/{code:int}", (HttpContext ctx, int code) => Send(ctx, code, null));

app.Run();

record Item(int ItemId, string Name, List<string> Tags, double? Price);

static class Payload
{
    static readonly ConcurrentDictionary<(int, int), byte[]> Cache = new();

    /// Same bytes as tests/payloads.py det_bytes: a chain of SHA-256 blocks seeded with str(seed).
    public static byte[] Det(int n, int seed)
    {
        if (Cache.TryGetValue((n, seed), out var hit)) return hit;
        var outp = new byte[n];
        var block = SHA256.HashData(Encoding.ASCII.GetBytes(seed.ToString()));
        for (var pos = 0; pos < n; pos += block.Length)
        {
            block.AsSpan(0, Math.Min(block.Length, n - pos)).CopyTo(outp.AsSpan(pos));
            block = SHA256.HashData(block);
        }
        if (Cache.Count > 64) Cache.Clear();
        return Cache[(n, seed)] = outp;
    }

    public static byte[] Compress(byte[] raw, Func<Stream, Stream> wrap)
    {
        using var ms = new MemoryStream();
        using (var z = wrap(ms)) z.Write(raw);
        return ms.ToArray();
    }
}
