import Foundation

/// Names the implicitly cached ebook file after the server's file id, so a replaced file
/// (new id in the download URL) is a cache miss instead of serving the old bytes.
public enum EbookCacheName {
    /// `<item>.<fileid>.<ext>`; the file id is the last path component of the download URL.
    public static func fileName(itemKey: String, remote: URL, ext: String) -> String {
        "\(itemKey).\(sanitize(remote.lastPathComponent)).\(ext)"
    }

    /// Cached files of this item (current or older name, including the pre-fix `<item>.<ext>`) that are not `current`.
    public static func staleNames(in names: [String], itemKey: String, current: String) -> [String] {
        names.filter { $0 != current && ($0.hasPrefix(itemKey + ".")) && isOwn($0, itemKey: itemKey) }
    }

    private static func isOwn(_ name: String, itemKey: String) -> Bool {
        // `<item>.<ext>` or `<item>.<fileid>.<ext>`: at most one extra dot-part, so item "a" never matches item "a.b".
        name.dropFirst(itemKey.count + 1).split(separator: ".", omittingEmptySubsequences: false).count <= 2
    }

    private static func sanitize(_ s: String) -> String {
        let allowed = Set("abcdefghijklmnopqrstuvwxyzABCDEFGHIJKLMNOPQRSTUVWXYZ0123456789-_")
        let out = String(s.map { allowed.contains($0) ? $0 : "_" })
        return out.isEmpty ? "file" : String(out.prefix(80))
    }
}
