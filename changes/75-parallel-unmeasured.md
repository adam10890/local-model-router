# Fixed

- A server with several slots runs requests in parallel again. A second normal
  or high priority request was refused with HTTP 429 because its speed had not
  been measured. Live slot count and token budget still limit parallel work, and
  requests past the slot count wait in the queue.
