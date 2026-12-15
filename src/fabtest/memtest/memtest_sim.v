// The memory test without the fabric: memcore (the controller) on the fabric's BlockRAM_1KB RTL.
//   +trace=FILE +tail=N   fault-free: per clock "<rst_n><start> <done><fail><bad>" after the edge
//   +faults=FILE          lines "id kind ram word bit other_word other_bit": one test per fault,
//                         stopped three clocks after the first fail; "R id done fail bad clock"
// bad is written lowest BlockRAM first.
`timescale 1ns/1ps
module fab_bram #(parameter K = 0) (
    input wire clk, input wire [7:0] rd_addr, output wire [31:0] rd_data, input wire [7:0] wr_addr,
    input wire [31:0] wr_data, input wire C0, input wire C1, input wire C2, input wire C3, input wire C4, input wire C5
);
    BlockRAM_1KB ram (.clk(clk), .rd_addr(rd_addr), .rd_data(rd_data), .wr_addr(wr_addr), .wr_data(wr_data),
        .C0(C0), .C1(C1), .C2(C2), .C3(C3), .C4(C4), .C5(C5));
    always @(memtest_sim.arm) begin
        ram.memory_cell.fk = memtest_sim.fm == K ? memtest_sim.fk : 0;
        ram.memory_cell.fa = memtest_sim.fa;
        ram.memory_cell.fb = memtest_sim.fb;
        ram.memory_cell.fo = memtest_sim.fo;
        ram.memory_cell.fn = memtest_sim.fn;
    end
endmodule

module memtest_sim;
    parameter NB = 1;
    localparam LIMIT = 1000000;
    reg clk = 0, rst_n = 0, start = 0, arm = 0;
    wire done, fail;
    wire [NB-1:0] bad;
    integer fk = 0, fm = 0, fa = 0, fb = 0, fo = 0, fn = 0;
    integer id, fh, n, i, cyc, reset, tail, seen;
    reg [8*1024-1:0] name;
    memcore dut (.clk(clk), .rst_n(rst_n), .start(start), .done(done), .fail(fail), .bad(bad));
    always #10 clk = ~clk;
    task show;   // one clock, then a trace line
        begin
            @(negedge clk);
            $fwrite(fh, "%b%b %b%b", rst_n, start, done, fail);
            for (i = 0; i < NB; i = i + 1) $fwrite(fh, "%b", bad[i]);
            $fwrite(fh, "\n");
        end
    endtask
    initial begin
        if (!$value$plusargs("reset=%d", reset)) reset = 4;
        if (!$value$plusargs("tail=%d", tail)) tail = 4;
        @(negedge clk);
        if ($value$plusargs("trace=%s", name)) begin
            fh = $fopen(name, "w");
            repeat (reset) show;
            rst_n = 1; start = 1; cyc = 0;
            while (done !== 1'b1 && cyc < LIMIT) begin show; cyc = cyc + 1; end
            repeat (tail) show;
            $fclose(fh);
        end
        if ($value$plusargs("faults=%s", name)) begin
            fh = $fopen(name, "r");
            n = $fscanf(fh, "%d %d %d %d %d %d %d", id, fk, fm, fa, fb, fo, fn);
            while (n == 7) begin
                arm = ~arm;
                rst_n = 0; start = 0;
                repeat (reset) @(negedge clk);
                rst_n = 1; start = 1; cyc = 0; seen = 0;
                while (done !== 1'b1 && seen < 3 && cyc < LIMIT) begin
                    @(negedge clk);
                    if (fail !== 1'b0) seen = seen + 1;
                    else cyc = cyc + 1;
                end
                $write("R %0d %b %b ", id, done, fail);
                for (i = 0; i < NB; i = i + 1) $write("%b", bad[i]);
                $write(" %0d\n", cyc);
                n = $fscanf(fh, "%d %d %d %d %d %d %d", id, fk, fm, fa, fb, fo, fn);
            end
            $fclose(fh);
        end
        $finish;
    end
endmodule
