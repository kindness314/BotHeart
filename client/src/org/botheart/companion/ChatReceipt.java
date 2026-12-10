package org.botheart.companion;

/** Interprets acknowledgments without inferring delivery from chat history. */
enum ChatReceipt {
    UNCONFIRMED, UNKNOWN, ACCEPTED, COMPLETED, REJECTED;

    static ChatReceipt resolve(String requestId, String receiptId, String status, boolean legacyReply) {
        if (receiptId == null) return legacyReply ? COMPLETED : UNCONFIRMED;
        if (!requestId.equals(receiptId)) return UNCONFIRMED;
        return switch (status) {
            case "accepted" -> ACCEPTED;
            case "completed" -> COMPLETED;
            case "rejected" -> REJECTED;
            // A missing receipt may have expired even though the message was delivered.
            case "unknown" -> UNKNOWN;
            default -> UNCONFIRMED;
        };
    }

    static ChatReceipt fromHttpError(int code) {
        return switch (code) {
            case 400, 411, 413, 415, 422 -> REJECTED;
            default -> UNCONFIRMED;
        };
    }
}
