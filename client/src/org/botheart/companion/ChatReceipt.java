package org.botheart.companion;

/** Interprets acknowledgments without inferring delivery from chat history. */
enum ChatReceipt {
    UNCONFIRMED, ABSENT, ACCEPTED, COMPLETED, REJECTED;

    static ChatReceipt resolve(String requestId, String receiptId, String status, boolean legacyReply) {
        if (receiptId == null) return legacyReply ? COMPLETED : UNCONFIRMED;
        if (!requestId.equals(receiptId)) return UNCONFIRMED;
        return switch (status) {
            case "accepted" -> ACCEPTED;
            case "completed" -> COMPLETED;
            case "rejected" -> REJECTED;
            case "unknown" -> ABSENT;
            default -> UNCONFIRMED;
        };
    }

    static boolean absentIsFinal(long sentAt, long now) {
        // Allow more time than the proxy's 190-second client timeout.
        return now >= sentAt && now - sentAt >= 200_000;
    }

    static ChatReceipt fromHttpError(int code) {
        return switch (code) {
            case 400, 411, 413, 415, 422 -> REJECTED;
            default -> UNCONFIRMED;
        };
    }
}
