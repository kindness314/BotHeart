package org.botheart.companion;

import static org.botheart.companion.ChatReceipt.*;

public class ChatReceiptTest {
    public static void main(String[] args) {
        String id = "55bb7f51-e577-430d-b79d-b363f64519c6";
        check(resolve(id, null, "", true) == COMPLETED, "legacy POST reply acknowledges delivery");
        check(resolve(id, null, "", false) == UNCONFIRMED, "legacy history cannot acknowledge an ambiguous POST");
        check(resolve(id, id, "unknown", false) == UNKNOWN, "an expired or missing receipt leaves delivery uncertain");
        check(resolve(id, "other", "unknown", false) == UNCONFIRMED, "absence for another request is inconclusive");
        check(resolve(id, id, "pending", false) == UNCONFIRMED, "an unfinished claim is not retryable");
        check(resolve(id, "other", "rejected", true) == UNCONFIRMED, "a mismatched receipt cannot permit retry");
        check(resolve(id, "", "", true) == UNCONFIRMED, "a malformed receipt cannot fall back to a legacy success");
        check(resolve(id, id, "accepted", false) == ACCEPTED, "matching receipt confirms the message was saved");
        check(resolve(id, id, "completed", false) == COMPLETED, "matching receipt confirms completion after restart");
        check(resolve(id, id, "rejected", false) == REJECTED, "matching rejection permits an explicit retry");
        check(fromHttpError(429) == UNCONFIRMED, "an old-server 429 cannot confirm where processing stopped");
        check(fromHttpError(504) == UNCONFIRMED, "a gateway timeout cannot permit retry");
        check(fromHttpError(422) == REJECTED, "a validation failure permits editing the draft");
        System.out.println("13 chat receipt assertions passed");
    }

    private static void check(boolean ok, String name) {
        if (!ok) throw new AssertionError(name);
    }
}
