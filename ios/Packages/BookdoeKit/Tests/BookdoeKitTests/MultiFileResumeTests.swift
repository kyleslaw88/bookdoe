import XCTest
@testable import BookdoeKit

/// #950: a two-file audiobook whose asset has no duration must resume into file 2 and keep a drag across the boundary.
final class MultiFileResumeTests: XCTestCase {
    var client: MockHTTPClient!
    var creds: InMemoryCredentialStore!
    var provider: BookdoeProvider!
    let server = makeServer(.bookdoe)

    override func setUp() {
        client = MockHTTPClient()
        creds = InMemoryCredentialStore()
        provider = BookdoeProvider(server: server, client: client, credentials: creds, appVersion: "1.2")
    }

    func detail(files: [[String: Any]], progress: [String: Any], manifestDuration: Any = NSNull()) async throws -> MediaDetail {
        try creds.save(Credential(accessToken: "t"), for: server.id)
        client.enqueueJSON(200, ["id": "w1", "title": "Because of Winn-Dixie", "authors": [], "narrators": [], "series": [], "has_cover": false,
                                 "assets": [["id": "a1", "kind": "audiobook", "format": "mp3", "readable": true, "duration_seconds": NSNull()],
                                            ["id": "e1", "kind": "ebook", "format": "epub", "readable": true]],
                                 "formats": ["audiobook", "ebook"], "updated_at": 1.0, "progress": []])
        client.enqueueJSON(200, ["work_id": "w1", "asset_id": "a1", "kind": "audiobook", "format": "mp3", "files": files, "chapters": [],
                                 "duration_seconds": manifestDuration, "progress": progress])
        client.enqueueJSON(200, ["work_id": "w1", "asset_id": "e1", "kind": "ebook", "format": "epub", "files": [], "download_url": "/f/e", "progress": ["location": "x", "percent": 0.5]])
        return try await provider.detail(id: "w1")
    }

    let twoFiles: [[String: Any]] = [["id": "f1", "title": "01", "size_bytes": 4372000, "duration_seconds": 4372, "url": "/f/1"],
                                     ["id": "f2", "title": "02", "size_bytes": 4546000, "duration_seconds": 4546, "url": "/f/2"]]

    func testResumeIntoTrackTwo() async throws {
        let d = try await detail(files: twoFiles, progress: ["file_id": "f2", "position": 100, "percent": 0.5, "updated_at": 5.0])
        XCTAssertEqual(d.tracks.map(\.startOffset), [0, 4372])
        XCTAssertEqual(d.position?.trackIndex, 1)
        XCTAssertEqual(d.position?.positionInTrack, 100)
        XCTAssertEqual(d.position?.absolutePosition, 4472)
    }

    func testDragAcrossTheBoundaryStaysInTrackTwo() async throws {
        let d = try await detail(files: twoFiles, progress: [:])
        XCTAssertEqual(d.locate(absolute: 4371).index, 0)
        let after = d.locate(absolute: 4400)
        XCTAssertEqual(after.index, 1)
        XCTAssertEqual(after.offset, 28, accuracy: 0.001)
        XCTAssertEqual(d.locate(absolute: 8000).index, 1)
    }

    func testMissingFileDurationDoesNotCollapseOffsets() async throws {
        var files = twoFiles
        files.append(["id": "f3", "title": "03", "size_bytes": 1000000, "url": "/f/3"])
        files[1]["duration_seconds"] = NSNull()
        let d = try await detail(files: files, progress: ["file_id": "f3", "position": 10, "percent": 0.9])
        XCTAssertEqual(d.tracks[1].startOffset, 4372)
        XCTAssertGreaterThan(d.tracks[2].startOffset, d.tracks[1].startOffset)
        XCTAssertEqual(d.locate(absolute: d.tracks[2].startOffset + 5).index, 2)
    }

    func testUnknownSavedFileFallsBackToPercentNotTrackOne() async throws {
        let d = try await detail(files: twoFiles, progress: ["file_id": "gone", "position": 3, "percent": 0.75], manifestDuration: 8918)
        let total = 8918.0
        XCTAssertEqual(d.position?.absolutePosition ?? 0, 0.75 * total, accuracy: 0.001)
        XCTAssertEqual(d.position?.trackIndex, 1)
        XCTAssertEqual(d.position?.trackID, "f2")
    }

    func testSwitchFromEbookKeepsAudioPosition() async throws {
        let d = try await detail(files: twoFiles, progress: ["file_id": "f2", "position": 600, "percent": 0.55])
        XCTAssertEqual(d.ebookPosition?.percent, 0.5)
        XCTAssertEqual(d.position?.trackID, "f2")
        XCTAssertEqual(d.position?.absolutePosition, 4972)
    }

    func testStartOfBookGuardHoldsUntilScrub() {
        var g = StartOfBookGuard(savedFraction: 0.5)
        XCTAssertTrue(g.shouldHold(absolute: 16, total: 8918))
        XCTAssertFalse(g.shouldHold(absolute: 4472, total: 8918))
        g.userScrubbed()
        XCTAssertFalse(g.shouldHold(absolute: 16, total: 8918))
        XCTAssertFalse(StartOfBookGuard(savedFraction: 0.001).shouldHold(absolute: 3, total: 8918))
        XCTAssertFalse(StartOfBookGuard(savedFraction: nil).shouldHold(absolute: 3, total: 8918))
    }

    func testScrubReportCarriesSeekFlag() async throws {
        try creds.save(Credential(accessToken: "t"), for: server.id)
        client.enqueueJSON(200, ["items": [["asset_id": "a1", "applied": true]]])
        _ = try await provider.reportProgress(ProgressUpdate(serverID: server.id, itemID: "w1", assetID: "a1", trackID: "f2", seek: true), session: nil)
        XCTAssertEqual((client.last?.bodyJSON?["items"] as? [[String: Any]])?.first?["seek"] as? Bool, true)
        client.enqueueJSON(200, ["items": [["asset_id": "a1", "applied": true]]])
        _ = try await provider.reportProgress(ProgressUpdate(serverID: server.id, itemID: "w1", assetID: "a1", trackID: "f2"), session: nil)
        XCTAssertNil((client.last?.bodyJSON?["items"] as? [[String: Any]])?.first?["seek"])
    }
}
