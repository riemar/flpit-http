// C ABI over System.Net.Http.HttpClient, compiled with NativeAOT: no CLR install, no pythonnet.
using System;
using System.Collections.Generic;
using System.IO;
using System.Net;
using System.Net.Http;
using System.Runtime.CompilerServices;
using System.Runtime.InteropServices;
using System.Text;
using System.Threading;
using System.Threading.Tasks;

namespace FlpitNetAot;

sealed class Resp
{
    public int Status;
    public byte[] Meta = Array.Empty<byte>();   // "version\0reason\0name\0value\0name\0value\0..."
    public byte[] Body = Array.Empty<byte>();
    public int BodyLength;
    public Stream? Stream;
    public HttpResponseMessage? Message;
    public string? Error; public int ErrorKind;  // 1 http, 2 timeout, 3 canceled, 4 format
    /// Buffered mode, known Content-Length >= Pipeline.DeferThreshold: the body is not read here;
    /// the host allocates its final buffer and reads into it (fh_resp_read_into[_async]). -1 = none.
    public long Deferred = -1;
    /// Covers the rest of HttpClient.Timeout (and the caller's token) while a deferred body is read.
    public CancellationTokenSource? BodyCts;
    public CancellationToken CallerToken;
    /// Buffered body of unknown length, collected in segments (no MemoryStream doubling); the host
    /// allocates SegmentedLength bytes and gathers them with fh_resp_gather. -1 = not segmented.
    public List<byte[]>? Segments;
    public int LastSegmentLength;
    public long SegmentedLength = -1;
}

public static unsafe class Exports
{
    static T Get<T>(IntPtr h) where T : class => (T)GCHandle.FromIntPtr(h).Target!;
    static IntPtr New(object o) => GCHandle.ToIntPtr(GCHandle.Alloc(o));
    static string Str(byte* p, int n) => Encoding.UTF8.GetString(p, n);

    [UnmanagedCallersOnly(EntryPoint = "fh_client_new")]
    public static IntPtr ClientNew(int maxConn, double timeoutSeconds, int redirect, int decompress)
    {
        try
        {
            var h = new SocketsHttpHandler
            {
                MaxConnectionsPerServer = maxConn, AllowAutoRedirect = redirect != 0, UseCookies = false,
                AutomaticDecompression = decompress != 0 ? DecompressionMethods.All : DecompressionMethods.None,
            };
            return New(new HttpClient(h) { Timeout = timeoutSeconds <= 0 ? Timeout.InfiniteTimeSpan : TimeSpan.FromSeconds(timeoutSeconds) });
        }
        catch { return IntPtr.Zero; }
    }

    // Every export catches everything: an exception escaping an UnmanagedCallersOnly method
    // terminates the process (FailFast).

    [UnmanagedCallersOnly(EntryPoint = "fh_free")]
    public static void Free(IntPtr h)
    {
        try
        {
            var gch = GCHandle.FromIntPtr(h);
            var o = gch.Target;
            if (o is Resp r) { r.Stream?.Dispose(); r.Message?.Dispose(); r.BodyCts?.Dispose(); }
            // HttpClient: only the handle is released (fh_client_dispose disposes). Requests still in
            // flight keep the client alive; an abandoned one is collected by the .NET GC.
            else if (o is CancellationTokenSource s) s.Dispose();
            gch.Free();
        }
        catch { }
    }

    /// Dispose a client but keep its handle valid (a send racing with close then fails cleanly
    /// with ObjectDisposedException instead of touching a freed handle). Free it with fh_free later.
    [UnmanagedCallersOnly(EntryPoint = "fh_client_dispose")]
    public static void ClientDispose(IntPtr h) { try { Get<HttpClient>(h).Dispose(); } catch { } }

    [UnmanagedCallersOnly(EntryPoint = "fh_cts_new")] public static IntPtr CtsNew() => New(new CancellationTokenSource());

    [UnmanagedCallersOnly(EntryPoint = "fh_cts_cancel")]
    public static void CtsCancel(IntPtr h) { try { Get<CancellationTokenSource>(h).Cancel(); } catch { } }

    static CancellationToken Tok(IntPtr cts) => cts == IntPtr.Zero ? CancellationToken.None : Get<CancellationTokenSource>(cts).Token;

    static string ReadStr(byte* p, int len, ref int pos)
    {
        if (pos + 4 > len) throw new FormatException("malformed header block");
        var n = *(int*)(p + pos); pos += 4;
        if (n < 0 || pos + n > len) throw new FormatException("malformed header block");
        var s = Encoding.UTF8.GetString(p + pos, n); pos += n;
        return s;
    }

    /// Bumped whenever an export's signature or a wire format changes.
    [UnmanagedCallersOnly(EntryPoint = "fh_abi_version")] public static int AbiVersion() => 7;

    static HttpRequestMessage Build(byte* method, int mlen, byte* url, int ulen, byte* hdrs, int hlen, byte* body, int blen)
    {
        var req = new HttpRequestMessage(new HttpMethod(Str(method, mlen)), Str(url, ulen));
        if (blen >= 0) req.Content = new ByteArrayContent(new ReadOnlySpan<byte>(body, blen).ToArray());
        // hdrs: repeated [int32 nameLen][name UTF-8][int32 valueLen][value UTF-8], little-endian.
        var pos = 0;
        while (pos < hlen)
        {
            var n = ReadStr(hdrs, hlen, ref pos);
            var v = ReadStr(hdrs, hlen, ref pos);
            try { AddHeader(req, n, v); }
            catch (Exception e) when (e is ArgumentException or InvalidOperationException)
            {
                throw new FormatException($"invalid header '{n}': {e.Message}", e);
            }
        }
        return req;
    }

    static void AddHeader(HttpRequestMessage req, string n, string v)
    {
        if (n.StartsWith("Content-", StringComparison.OrdinalIgnoreCase) || n.Equals("Expires", StringComparison.OrdinalIgnoreCase)
            || n.Equals("Last-Modified", StringComparison.OrdinalIgnoreCase) || n.Equals("Allow", StringComparison.OrdinalIgnoreCase))
        {
            req.Content ??= new ByteArrayContent(Array.Empty<byte>());
            req.Content.Headers.Remove(n);      // replaces the default Content-Type
            req.Content.Headers.Add(n, v);
        }
        else req.Headers.Add(n, v);
    }

    internal static byte[] Meta(HttpResponseMessage m)
    {
        var sb = new StringBuilder();
        sb.Append("HTTP/").Append(m.Version.Major).Append('.').Append(m.Version.Minor).Append('\0').Append(m.ReasonPhrase ?? "").Append('\0');
        foreach (var kv in m.Headers) foreach (var v in kv.Value) sb.Append(kv.Key).Append('\0').Append(v).Append('\0');
        foreach (var kv in m.Content.Headers) foreach (var v in kv.Value) sb.Append(kv.Key).Append('\0').Append(v).Append('\0');
        return Encoding.UTF8.GetBytes(sb.ToString());
    }

    internal static void Fail(Resp r, Exception e, CancellationToken token)
    {
        if (e is AggregateException a && a.InnerException is not null) e = a.InnerException;
        r.Error = e.GetType().Name + ": " + e.Message;
        r.ErrorKind = e switch
        {
            OperationCanceledException when token.IsCancellationRequested => 3,
            OperationCanceledException => 2,           // HttpClient.Timeout
            FormatException => 4,
            _ => 1,
        };
    }

    /// Blocking send (runs the async pipeline: .NET's sync Send ignores Timeout while buffering a slow body).
    [UnmanagedCallersOnly(EntryPoint = "fh_send")]
    public static IntPtr Send(IntPtr client, byte* method, int mlen, byte* url, int ulen, byte* hdrs, int hlen,
                              byte* body, int blen, int stream, IntPtr cts)
    {
        var r = new Resp(); var token = CancellationToken.None;
        try
        {
            token = Tok(cts);
            var req = Build(method, mlen, url, ulen, hdrs, hlen, body, blen);
            Pipeline.Run(Get<HttpClient>(client), req, stream != 0, token, r).GetAwaiter().GetResult();
        }
        catch (Exception e) { Fail(r, e, token); }
        return New(r);
    }

    /// Async send: copies the request synchronously; on completion (user, resp) goes onto the
    /// completion queue, which the host drains in batches with fh_completions_wait. .NET threads
    /// never call into the host: on free-threaded CPython each foreign-thread call creates and
    /// destroys a Python thread state (~275 µs on 3.14t).
    [UnmanagedCallersOnly(EntryPoint = "fh_send_async")]
    public static void SendAsync(IntPtr client, byte* method, int mlen, byte* url, int ulen, byte* hdrs, int hlen,
                                 byte* body, int blen, int stream, IntPtr cts, IntPtr user)
    {
        var r = new Resp(); var token = CancellationToken.None;
        try
        {
            token = Tok(cts);
            var req = Build(method, mlen, url, ulen, hdrs, hlen, body, blen);
            var c = Get<HttpClient>(client);
            Pipeline.Run(c, req, stream != 0, token, r).ContinueWith(_ => Complete(user, r), TaskScheduler.Default);
        }
        catch (Exception e) { Fail(r, e, token); Complete(user, r); }
    }

    static readonly System.Collections.Concurrent.ConcurrentQueue<(IntPtr User, IntPtr Resp)> s_done = new();
    static readonly SemaphoreSlim s_ready = new(0);
    static int s_shutdown;

    static void Complete(IntPtr user, Resp r) => Enqueue(user, New(r));

    internal static void Enqueue(IntPtr user, IntPtr value)
    {
        s_done.Enqueue((user, value));
        s_ready.Release();
    }

    /// Wait up to timeoutMs (-1 = forever) for completions and copy up to max (user, resp) pairs
    /// into pairs[0..2*max). Returns the number of pairs, 0 on timeout, -1 after fh_shutdown.
    [UnmanagedCallersOnly(EntryPoint = "fh_completions_wait")]
    public static int CompletionsWait(IntPtr* pairs, int max, int timeoutMs)
    {
        try
        {
            if (Volatile.Read(ref s_shutdown) != 0) return -1;
            if (!s_ready.Wait(timeoutMs)) return 0;
            if (Volatile.Read(ref s_shutdown) != 0) return -1;
            int n = 0;
            while (true)
            {
                if (!s_done.TryDequeue(out var item)) break;     // count and queue are kept in step
                pairs[2 * n] = item.User; pairs[2 * n + 1] = item.Resp;
                if (++n == max || !s_ready.Wait(0)) break;
            }
            return n;
        }
        catch { return 0; }
    }

    /// Wake and stop the host's completion waiter (Python: atexit).
    [UnmanagedCallersOnly(EntryPoint = "fh_shutdown")]
    public static int Shutdown(int timeoutMs)
    {
        Volatile.Write(ref s_shutdown, 1);
        try { s_ready.Release(); } catch { }
        return 0;
    }

    [UnmanagedCallersOnly(EntryPoint = "fh_resp_info")]
    public static int RespInfo(IntPtr h, byte** meta, int* metaLen, byte** body, int* bodyLen, byte** err, int* errLen,
                               int* errKind, long* deferred, long* segmented)
    {
        try
        {
            var r = Get<Resp>(h);
            *deferred = r.Deferred; *segmented = r.SegmentedLength;
            return RespInfoCore(h, meta, metaLen, body, bodyLen, err, errLen, errKind);
        }
        catch { *metaLen = 0; *bodyLen = 0; *errLen = 0; *errKind = 1; *deferred = -1; *segmented = -1; return 0; }
    }

    /// Copy a segmented body into host memory of SegmentedLength bytes and drop the segments.
    [UnmanagedCallersOnly(EntryPoint = "fh_resp_gather")]
    public static int RespGather(IntPtr h, byte* dest)
    {
        try
        {
            var r = Get<Resp>(h);
            var segs = r.Segments!;
            long at = 0;
            for (int i = 0; i < segs.Count; i++)
            {
                var len = i == segs.Count - 1 ? r.LastSegmentLength : segs[i].Length;
                new ReadOnlySpan<byte>(segs[i], 0, len).CopyTo(new Span<byte>(dest + at, len));
                at += len;
            }
            r.Segments = null;
            return 0;
        }
        catch { return -2; }
    }

    static int RespInfoCore(IntPtr h, byte** meta, int* metaLen, byte** body, int* bodyLen, byte** err, int* errLen, int* errKind)
    {
        var r = Get<Resp>(h);
        // Pinned for the handle's lifetime via pinned GCHandles stored on the object.
        *meta = Pin(r, r.Meta); *metaLen = r.Meta.Length;
        *body = Pin(r, r.Body); *bodyLen = r.BodyLength;
        var e = r.Error is null ? Array.Empty<byte>() : Encoding.UTF8.GetBytes(r.Error);
        *err = Pin(r, e); *errLen = e.Length; *errKind = r.ErrorKind;
        return r.Status;
    }

    static readonly ConditionalWeakTable<Resp, List<GCHandle>> pins = new();
    static byte* Pin(Resp r, byte[] a)
    {
        if (a.Length == 0) return null;
        var h = GCHandle.Alloc(a, GCHandleType.Pinned);
        pins.GetOrCreateValue(r).Add(h);
        return (byte*)h.AddrOfPinnedObject();
    }

    [UnmanagedCallersOnly(EntryPoint = "fh_resp_unpin")]
    public static void RespUnpin(IntPtr h)
    {
        try
        {
            var r = Get<Resp>(h);
            if (pins.TryGetValue(r, out var l)) { foreach (var p in l) p.Free(); l.Clear(); }
        }
        catch { }
    }

    /// Read a deferred body into host memory [dest, dest+n). Returns bytes read (== n on success),
    /// -1 canceled by the caller's token, -2 I/O or protocol error, -3 HttpClient.Timeout elapsed.
    [UnmanagedCallersOnly(EntryPoint = "fh_resp_read_into")]
    public static long RespReadInto(IntPtr h, byte* dest, long n)
    {
        try { return Pipeline.ReadInto(Get<Resp>(h), (IntPtr)dest, n).GetAwaiter().GetResult(); }
        catch { return -2; }
    }

    /// As fh_resp_read_into, without blocking: the result goes onto the completion queue as (user, result).
    [UnmanagedCallersOnly(EntryPoint = "fh_resp_read_into_async")]
    public static void RespReadIntoAsync(IntPtr h, byte* dest, long n, IntPtr user)
    {
        try
        {
            Pipeline.ReadInto(Get<Resp>(h), (IntPtr)dest, n).ContinueWith(t => Enqueue(user, (IntPtr)(t.IsCompletedSuccessfully ? t.Result : -2)),
                                                                   TaskScheduler.Default);
        }
        catch { Enqueue(user, (IntPtr)(-2)); }
    }

    /// Stream read into caller memory; returns bytes read, -1 canceled, -2 error.
    [UnmanagedCallersOnly(EntryPoint = "fh_resp_read")]
    public static int RespRead(IntPtr h, byte* dest, int count, IntPtr cts)
    {
        try
        {
            var r = Get<Resp>(h);
            var mem = new UnmanagedMemory(dest, count).Memory;
            return r.Stream!.ReadAsync(mem, Tok(cts)).AsTask().GetAwaiter().GetResult();
        }
        catch (OperationCanceledException) { return -1; }
        catch { return -2; }
    }
}

static class Pipeline
{
    /// Buffered bodies at least this large (with a known length) are read straight into the host's
    /// final buffer instead of a .NET array that the host then copies.
    internal const long DeferThreshold = 256 * 1024;

    /// Buffered mode does not use HttpCompletionOption.ResponseContentRead: HttpClient would buffer
    /// the body in a growing MemoryStream (and we would copy it again). It reads headers, then the
    /// body itself, with the rest of HttpClient.Timeout enforced by a linked CancellationTokenSource.
    internal static async Task Run(HttpClient c, HttpRequestMessage req, bool stream, CancellationToken token, Resp r)
    {
        var started = System.Diagnostics.Stopwatch.GetTimestamp();
        try
        {
            using (req)
            {
                var m = await c.SendAsync(req, HttpCompletionOption.ResponseHeadersRead, token).ConfigureAwait(false);
                r.Status = (int)m.StatusCode;
                r.Meta = Exports.Meta(m);
                if (stream) { r.Message = m; r.Stream = await m.Content.ReadAsStreamAsync(token).ConfigureAwait(false); return; }

                // Responses that never carry a body, whatever Content-Length says (RFC 9110 6.3).
                if (req.Method == HttpMethod.Head || r.Status is 204 or 304 || r.Status < 200)
                {
                    m.Dispose();
                    return;
                }

                var bodyCts = CancellationTokenSource.CreateLinkedTokenSource(token);
                if (c.Timeout != Timeout.InfiniteTimeSpan)
                {
                    var left = c.Timeout - System.Diagnostics.Stopwatch.GetElapsedTime(started);
                    bodyCts.CancelAfter(left > TimeSpan.Zero ? left : TimeSpan.Zero);
                }
                var length = m.Content.Headers.ContentLength;
                if (length is long big && big >= DeferThreshold && m.Content.Headers.ContentEncoding.Count == 0)
                {
                    r.Message = m; r.BodyCts = bodyCts; r.CallerToken = token; r.Deferred = big;
                    r.Stream = await m.Content.ReadAsStreamAsync(bodyCts.Token).ConfigureAwait(false);
                    return;
                }
                using (bodyCts)
                using (m)
                {
                    try
                    {
                        using var s = await m.Content.ReadAsStreamAsync(bodyCts.Token).ConfigureAwait(false);
                        if (length is long n && n <= Array.MaxLength && m.Content.Headers.ContentEncoding.Count == 0)
                        {
                            var buf = GC.AllocateUninitializedArray<byte>((int)n);
                            var got = await s.ReadAtLeastAsync(buf, buf.Length, throwOnEndOfStream: true, bodyCts.Token).ConfigureAwait(false);
                            r.Body = buf; r.BodyLength = got;
                        }
                        else
                        {
                            // Unknown length (chunked, or decompressed): fill segments of growing size.
                            var segs = new List<byte[]>();
                            long total = 0;
                            int size = 16 * 1024;
                            while (true)
                            {
                                var seg = GC.AllocateUninitializedArray<byte>(size);
                                var got = await s.ReadAtLeastAsync(seg, seg.Length, throwOnEndOfStream: false, bodyCts.Token).ConfigureAwait(false);
                                total += got;
                                if (got > 0) { segs.Add(seg); r.LastSegmentLength = got; }
                                if (got < seg.Length) break;
                                if (size < 4 * 1024 * 1024) size *= 2;
                            }
                            if (segs.Count == 1 && total <= int.MaxValue) { r.Body = segs[0]; r.BodyLength = (int)total; }
                            else if (segs.Count > 1) { r.Segments = segs; r.SegmentedLength = total; }
                        }
                    }
                    catch (EndOfStreamException e) { throw new HttpRequestException("the response ended prematurely", e); }
                }
            }
        }
        catch (Exception e) { Exports.Fail(r, e, token); }
    }

    /// Read a deferred body into [dest, dest+n): see fh_resp_read_into for the result codes.
    internal static async Task<long> ReadInto(Resp r, IntPtr dest, long n)
    {
        var token = r.BodyCts!.Token;
        long done = 0;
        try
        {
            while (done < n)
            {
                var chunk = (int)Math.Min(n - done, 1L << 30);
                Memory<byte> mem;
                unsafe { mem = new UnmanagedMemory((byte*)dest + done, chunk).Memory; }
                var got = await r.Stream!.ReadAtLeastAsync(mem, chunk, throwOnEndOfStream: false, token).ConfigureAwait(false);
                done += got;
                if (got < chunk) return -2;                // ended before Content-Length
            }
            return done;
        }
        catch (OperationCanceledException) { return r.CallerToken.IsCancellationRequested ? -1 : -3; }
        catch { return -2; }
    }
}

unsafe sealed class UnmanagedMemory : System.Buffers.MemoryManager<byte>
{
    readonly byte* _p; readonly int _n;
    public UnmanagedMemory(byte* p, int n) { _p = p; _n = n; }
    public override Span<byte> GetSpan() => new(_p, _n);
    public override System.Buffers.MemoryHandle Pin(int i = 0) => new(_p + i);
    public override void Unpin() { }
    protected override void Dispose(bool d) { }
}
