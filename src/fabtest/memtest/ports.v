// The logic around each BlockRAM's SRAM macro (config MP0): all BlockRAMs at once through
// four set-ups of their ports, on eight words.
//
//   set-up   write    read     always write (C4)   output register (C5)
//   0        16 bit   16 bit   no                  yes
//   1        8 bit    8 bit    yes                 yes
//   2        32 bit   32 bit   yes                 no
//   3        32 bit   code 3   yes                 no
//
// Code 3 is the unused width: it writes nothing and reads 32 bits. The read passes of 1 and 3
// write with it, so a write that gets through is a fault.
//
// Each set-up runs four data patterns, each a write pass and a read pass over the two rows
// and four bytes. All bits of a byte are the same: one bit of the byte's number, xor the row,
// xor the pattern's polarity; the bytes of a word differ in one of the two bits. The other
// polarity goes through the bytes in the other order: a byte write that also hits another
// byte is then not always repaired by the next one. A read pass also writes, to the other
// row: the right data where the write lands, the wrong data where it must not.
module port_test #(parameter N = 1) (
    input wire clk, input wire rst_n, input wire start,
    output wire done, output wire fail, output wire [N-1:0] bad
);
    reg run;
    reg [8:0] n;   // set-up, pattern, read pass, row, byte; n[8]: the last reads come out
    assign done = n[8] & n[1];
    always @(posedge clk)
        if (!rst_n) begin run <= 1'b0; n <= 9'd0; end
        else begin
            run <= run | start;
            if (run & ~done) n <= n + 9'd1;
        end

    wire [1:0] s = n[7:6];
    wire s0 = s == 2'd0, s1 = s == 2'd1, s2 = s == 2'd2, s3 = s == 2'd3;
    wire by = n[5], inv = n[4], rd = n[3] & ~n[8], row = n[2];
    wire [1:0] b = n[1:0] ^ {2{inv}};

    // width codes {C0, C1} and {C2, C3}: 0 32 bit, 1 16 bit, 2 8 bit, 3 unused
    wire [1:0] ww = {s1 | (s3 & rd), s0 | ((s1 | s3) & rd)};
    wire [1:0] rw = {s1 | s3, s0 | s3};
    wire wide = ww[0] ~^ ww[1];
    wire wrow = row ^ rd;

    // the data of bytes 0 to 3 in row r, and what is written: inverted where it must not land
    wire base = wrow ^ inv ^ (rd & ~s2);
    wire w0 = base ^ (wide ? 1'b0 : s0 ? by & b[1] : by ? b[1] : b[0]);
    wire w1 = s1 & ~rd ? ~w0 : base ^ (s0 ? (by ? b[1] : 1'b1) : ~by);
    wire w2 = base ^ by;
    wire w3 = ~base;
    // narrow ports: [17:16] byte or half to write, [20] write enable (C4 does it in set-up 1);
    // [25:24] byte or half to read
    wire [1:0] lane = s0 ? {1'b0, b[1]} : b;
    wire [31:0] wd;
    assign wd[7:0] = {8{w0}};
    assign wd[15:8] = {8{w1}};
    assign wd[17:16] = wide ? {2{w2}} : lane;
    assign wd[19:18] = {2{wide & w2}};
    assign wd[20] = wide ? w2 : s0 & ~rd;
    assign wd[23:21] = {3{wide & w2}};
    assign wd[25:24] = s2 | (s3 & ~rd) ? {2{w3}} : lane;
    assign wd[31:26] = {6{wide & w3}};

    // the data to come, one clock later, or two with the output register
    wire ebase = row ^ inv;
    wire [3:0] e = {~ebase, ebase ^ by,
                    ebase ^ (s0 ? (by ? b[1] : 1'b1) : ~by),
                    ebase ^ (s1 ? (by ? b[1] : b[0]) : s0 & by & b[1])};
    reg [3:0] e1, e2;
    reg rd1, rd2, c5a, c5;
    reg [1:0] rw1;
    always @(posedge clk) begin
        {e2, e1} <= {e1, e};
        {rd2, rd1} <= {rd1, rd};
        {c5, c5a} <= {c5a, s0 | s1};
        rw1 <= rw;
    end
    wire v = c5 ? rd2 : rd1;
    wire [3:0] x = c5 ? e2 : e1;

    reg [N-1:0] flag;
    genvar i;
    generate for (i = 0; i < N; i = i + 1) begin : g
        wire [31:0] q;
        fab_bram #(.K(i)) ram (.clk(clk), .rd_addr({7'b0, ~wrow}), .rd_data(q), .wr_addr({7'b0, wrow}), .wr_data(wd),
            .C0(ww[1]), .C1(ww[0]), .C2(rw1[1]), .C3(rw1[0]), .C4(~s0), .C5(c5));
        always @(posedge clk)
            if (!rst_n) flag[i] <= 1'b0;
            else if (v && q != {{8{x[3]}}, {8{x[2]}}, {8{x[1]}}, {8{x[0]}}}) flag[i] <= 1'b1;
    end endgenerate
    assign bad = flag;
    assign fail = |flag;
endmodule
