import XCTest
@testable import BookdoeKit

final class EbookCacheNameTests: XCTestCase {
    func testReplacedFileGetsNewName() {
        let old = URL(string: "https://h/api/v1/library/w1/files/04a50f34")!
        let new = URL(string: "https://h/api/v1/library/w1/files/240bd4d6")!
        XCTAssertNotEqual(EbookCacheName.fileName(itemKey: "w1", remote: old, ext: "epub"),
                          EbookCacheName.fileName(itemKey: "w1", remote: new, ext: "epub"))
        XCTAssertEqual(EbookCacheName.fileName(itemKey: "w1", remote: new, ext: "epub"), "w1.240bd4d6.epub")
    }

    func testSameFileKeepsName() {
        let u = URL(string: "https://h/api/v1/library/w1/files/240bd4d6")!
        XCTAssertEqual(EbookCacheName.fileName(itemKey: "w1", remote: u, ext: "epub"), EbookCacheName.fileName(itemKey: "w1", remote: u, ext: "epub"))
    }

    func testStaleIncludesLegacyAndOldButNotOtherItems() {
        let names = ["w1.epub", "w1.04a50f34.epub", "w1.240bd4d6.epub", "w1.x.y.epub", "w2.epub"]
        XCTAssertEqual(EbookCacheName.staleNames(in: names, itemKey: "w1", current: "w1.240bd4d6.epub").sorted(), ["w1.04a50f34.epub", "w1.epub"])
    }
}
