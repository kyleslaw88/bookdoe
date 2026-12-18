import Foundation

/// Where an ebook opens after the server's whisper sync wrote a percent with no location (the renderer resolves it).
public enum SyncedPlace {
    /// PDF page (1-based) that is `percent` of the way through a document of `pageCount` pages.
    public static func pdfPage(percent: Double, pageCount: Int) -> Int? {
        guard pageCount >= 1, percent >= 0 else { return nil }
        return max(1, min(pageCount, Int((percent * Double(pageCount)).rounded())))
    }
}
